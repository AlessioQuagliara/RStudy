"""Generazione AI lato server: client OpenAI-compatibile, coda in Postgres e worker.

Le richieste web accodano soltanto (enqueue); le chiamate al provider, che possono durare minuti,
le fa il processo `quart ai-worker`, così il server web non resta occupato.
"""

import asyncio
import hashlib
import json
import logging
import urllib.error
import urllib.request
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from quart import current_app
from pydantic import BaseModel, ValidationError
from sqlalchemy import delete, func, select, update
from sqlalchemy.exc import IntegrityError

from ..db import db
from ..models import AiJob, Course, CourseQuestion, Exercise, Flashcard, Lesson, Material, utcnow
from . import prompts
from .schemas import ExerciseGuide, ExerciseSet, ExtractedExerciseSet, Quiz, ReelSet, StudyPack

log = logging.getLogger(__name__)

ROME = ZoneInfo("Europe/Rome")
# Il percorso di studio con un reasoning model richiede 1-3 minuti: sotto i 120 s andava in timeout.
REQUEST_TIMEOUT_S = 300
# I modelli cloud sono reasoning model: i token di ragionamento si sommano alla risposta (vedi factory.ts del desktop).
# 12.000 come il desktop troncava il percorso di studio (finish_reason=length, verificato con deepseek-v4-pro):
# si pagano solo i token usati, quindi il minimo alto non costa nulla quando la risposta è breve.
MIN_MAX_TOKENS = 32_000
# Oltre il caso peggiore di un job: il percorso fa 2 chiamate, ognuna con una riparazione, da REQUEST_TIMEOUT_S l'una.
STALE_AFTER = timedelta(minutes=25)

KINDS: dict[str, tuple[str, type[BaseModel], callable]] = {
    "study_pack": (prompts.STUDY_PACK_SYSTEM, StudyPack, prompts.study_pack_user),
    "exercise_set": (prompts.EXERCISE_SET_SYSTEM, ExerciseSet, prompts.exercise_set_user),
    "reels": (prompts.REELS_SYSTEM, ReelSet, prompts.reels_user),
}
# Job del solver: il target è un materiale o un esercizio, non una lezione. Tenuti fuori da KINDS perché
# courses.lesson valida "kind in ai.KINDS" e il backup usa KINDS per i job di lezione.
SOLVER_KINDS: dict[str, tuple[str, type[BaseModel]]] = {
    "exercise_extract": (prompts.EXERCISE_EXTRACT_SYSTEM, ExtractedExerciseSet),
    "exercise_guide": (prompts.EXERCISE_GUIDE_SYSTEM, ExerciseGuide),
}


class AiError(Exception):
    """Errore con messaggio già sicuro da mostrare all'utente."""


# Versione dello schema nell'hash, come il desktop: un risultato di una versione precedente non viene riusato
# (esercizi senza percorso di studio, test con domande aperte, studi AI senza diagramma).
SCHEMA_VERSIONS = {
    "study_pack": 3,  # v3: LaTeX (KaTeX) nei campi generati
    "exercise_set": 4,  # v4: LaTeX in percorsi e quiz
    "reels": 1,
    "exercise_extract": 1,
    "exercise_guide": 1,
}


def _text_hash(kind: str, text: str) -> str:
    # Spazi normalizzati: riformattare il testo non invalida la cache.
    version = f"v{SCHEMA_VERSIONS[kind]}\n" if kind in SCHEMA_VERSIONS else ""
    return hashlib.sha256((version + " ".join(text.split())).encode()).hexdigest()


def source_hash(lesson: Lesson, kind: str = "study_pack") -> str:
    return _text_hash(kind, lesson.notes)


def material_source_hash(material: Material) -> str:
    return _text_hash("exercise_extract", material.extracted_text or "")


def exercise_source_hash(exercise: Exercise) -> str:
    return _text_hash("exercise_guide", f"{exercise.title}\n{exercise.statement}")


def today_start() -> datetime:
    """Mezzanotte di oggi a Roma: il limite giornaliero si azzera lì, come cloudUsageService.ts."""
    now = datetime.now(ROME)
    return now.replace(hour=0, minute=0, second=0, microsecond=0)


# Piano gratis (prova finita, nessun abbonamento): poche richieste al mese invece di AI_DAILY_LIMIT al giorno.
FREE_MONTHLY_LIMIT = 5


async def used_since(user_id, since: datetime) -> int:
    """Generazioni e domande al corso: condividono lo stesso limite, come le chiamate cloud del desktop."""
    jobs = await db().scalar(select(func.count()).select_from(AiJob).where(AiJob.user_id == user_id, AiJob.created_at >= since))
    questions = await db().scalar(
        select(func.count()).select_from(CourseQuestion).where(CourseQuestion.user_id == user_id, CourseQuestion.created_at >= since)
    )
    return jobs + questions


async def quota(user) -> tuple[int, int, str]:
    """(usate, limite, periodo): AI_DAILY_LIMIT al giorno in prova e con l'abbonamento, FREE_MONTHLY_LIMIT al mese nel piano gratis."""
    if user.has_access:
        return await used_since(user.id, today_start()), current_app.config["AI_DAILY_LIMIT"], "oggi"
    return await used_since(user.id, today_start().replace(day=1)), FREE_MONTHLY_LIMIT, "questo mese"


async def check_quota(user) -> None:
    used, limit, _ = await quota(user)
    if used < limit:
        return
    if user.has_access:
        raise AiError("Hai raggiunto il limite giornaliero di richieste AI. Si azzera a mezzanotte.")
    raise AiError(
        f"Hai usato le {limit} richieste AI gratuite di questo mese. Abbonati per averne "
        f"{current_app.config['AI_DAILY_LIMIT']} al giorno, oppure aspetta il primo del mese."
    )


# ---------- provider ----------


def _add_usage(usage: dict, reported: dict) -> None:
    """Somma i token riportati dal provider (OpenAI-compatibile, campi DeepSeek inclusi) in `usage`."""
    usage["calls"] = usage.get("calls", 0) + 1
    fields = {
        "prompt_tokens": reported.get("prompt_tokens"),
        "completion_tokens": reported.get("completion_tokens"),
        # Token di ragionamento: già compresi in completion_tokens, utili per capire dove va il costo.
        "reasoning_tokens": (reported.get("completion_tokens_details") or {}).get("reasoning_tokens"),
        # DeepSeek: parte del prompt servita dalla cache, a prezzo ridotto.
        "prompt_cache_hit_tokens": reported.get("prompt_cache_hit_tokens"),
    }
    for name, value in fields.items():
        if isinstance(value, int):
            usage[name] = usage.get(name, 0) + value


def _openai_chat(system: str, user: str, json_mode: bool = True, usage: dict | None = None) -> str:
    cfg = current_app.config
    body = json.dumps(
        {
            "model": cfg["AI_MODEL"],
            "messages": [{"role": "system", "content": system}, {"role": "user", "content": user}],
            "temperature": 0.3,
            "max_tokens": max(cfg["AI_MAX_TOKENS"], MIN_MAX_TOKENS),
            "stream": False,
            **({"response_format": {"type": "json_object"}} if json_mode else {}),
        }
    ).encode()
    req = urllib.request.Request(
        cfg["AI_BASE_URL"].rstrip("/") + "/chat/completions",
        data=body,
        headers={"Content-Type": "application/json", "Authorization": f"Bearer {cfg['AI_API_KEY']}"},
    )
    try:
        with urllib.request.urlopen(req, timeout=REQUEST_TIMEOUT_S) as resp:
            data = json.load(resp)
    except urllib.error.HTTPError as e:
        log.warning("provider AI: HTTP %s", e.code)
        if e.code == 429:
            raise AiError("Il servizio AI è sovraccarico. Riprova tra qualche minuto.") from None
        raise AiError("Il servizio AI non è disponibile in questo momento.") from None
    except (urllib.error.URLError, TimeoutError, json.JSONDecodeError) as e:
        log.warning("provider AI irraggiungibile: %s", type(e).__name__)
        raise AiError("Il servizio AI non ha risposto in tempo. Riprova.") from None
    if usage is not None:
        _add_usage(usage, data.get("usage") or {})
    choice = (data.get("choices") or [{}])[0]
    content = (choice.get("message") or {}).get("content") or ""
    if choice.get("finish_reason") == "length":
        log.warning("provider AI: risposta troncata (finish_reason=length)")
    if not content.strip():
        raise AiError("Il servizio AI ha restituito una risposta vuota.")
    return content


def _fake_chat(system: str, user: str) -> str:
    """Provider simulato per sviluppo e test: risposte fisse e valide, indicate come tali nell'interfaccia."""
    if system == prompts.COURSE_CHAT_SYSTEM:
        return "[Simulato] Risposta generata senza un modello AI reale, basata su [Fonte 1]."
    if system == prompts.REELS_SYSTEM:
        return json.dumps({"reels": [
            {"title": f"[Simulato] Reel {i}", "scenes": [
                {"caption": "Scena simulata: due concetti collegati.", "seconds": 4, "elements": [
                    {"type": "text", "text": "Concetto simulato", "x": 50, "y": 12, "size": "l"},
                    {"type": "box", "id": "a", "label": "Causa", "x": 30, "y": 50},
                    {"type": "box", "id": "b", "label": "Effetto", "x": 70, "y": 50, "color": "accent"},
                    {"type": "arrow", "start": "a", "end": "b", "label": "porta a"},
                ]},
                {"caption": "Scena simulata: un confronto.", "seconds": 4, "elements": [
                    {"type": "bars", "items": [{"label": "A", "value": 2}, {"label": "B", "value": 5}]},
                ]},
            ]}
            for i in (1, 2)
        ]})
    if system == prompts.EXERCISE_EXTRACT_SYSTEM:
        return json.dumps({"exercises": [
            {"title": "Esercizio simulato 1", "statement": "Calcola $\\lim_{x\\to 0} \\frac{\\sin x}{x}$.",
             "topic": "Limiti", "difficulty": 2, "sourceLabel": "Esercizio 1"},
            {"title": "Esercizio simulato 2", "statement": "Studia $f(x)=x^2$.", "topic": "Funzioni",
             "difficulty": 3, "sourceLabel": "Esercizio 2"},
        ]})
    if system == prompts.EXERCISE_GUIDE_SYSTEM:
        return json.dumps({
            "title": "Risoluzione simulata",
            "approach": "Strategia simulata: riconosci la forma e usa il limite notevole.",
            "prerequisites": ["Limiti notevoli"],
            "steps": [
                {"id": "s1", "title": "Riconosci la forma", "goal": "Obiettivo del primo passaggio.",
                 "hint": "SUGGERIMENTO SEGRETO", "explanation": "SPIEGAZIONE SEGRETA [Fonte 1]",
                 "formula": "$$\\lim_{x\\to 0}\\frac{\\sin x}{x}=1$$", "result": "RISULTATO SEGRETO 1",
                 "commonMistake": "ERRORE SEGRETO"},
                {"id": "s2", "title": "Concludi", "goal": "Obiettivo del secondo passaggio.",
                 "hint": "Secondo suggerimento.", "explanation": "Seconda spiegazione.", "formula": "",
                 "result": "RISULTATO 2", "commonMistake": None},
            ],
            "answer": "RISPOSTA FINALE SEGRETA",
            "missingContext": [],
        })
    if system == prompts.STUDY_PACK_SYSTEM:
        return json.dumps(
            {
                "summary_markdown": "[Simulato] Riassunto generato senza un modello AI reale. $x^2$",
                "key_points": [{"title": "Punto chiave", "explanation": "Spiegazione simulata. $x^2$"}],
                "study_outline": [{"topic": "Argomento", "subtopics": ["Sotto-argomento"]}],
                "mermaid_diagram": "flowchart TB\n  A(Argomento simulato) --> B(Concetto collegato)",
                "flashcards": [
                    {"front": f"Domanda simulata {i}: $x^2$", "back": f"Risposta simulata {i}. $x^2$",
                     "tags": ["simulato"], "difficulty": "medium"}
                    for i in (1, 2, 3)
                ],
                "self_check_questions": [{"question": "Domanda di autoverifica?", "answer": "Risposta. $x^2$"}],
            }
        )
    if system == prompts.QUIZ_SYSTEM:
        return json.dumps({"questions": [
            {"type": "multiple_choice", "id": f"es-{i}", "stage": "concetto", "topicIndex": min(i - 1, 1), "question": f"Domanda simulata {i}?",
             "options": ["Giusta", "Sbagliata A", "Sbagliata B", "Sbagliata C"], "correctAnswer": "Giusta",
             "explanation": "La risposta giusta è sempre la prima nel provider simulato. $x^2$", "difficulty": i}
            for i in (1, 2, 3)
        ]})
    return json.dumps(
        {
            "title": "[Simulato] Percorso di prova",
            "missingInfo": [],
            "topics": [
                {"title": f"Argomento simulato {i + 1}", "explanation": "Spiegazione simulata. $x^2$",
                 "keyRule": "Regola simulata. $x^2$",
                 "example": {"problem": "Esempio simulato. $x^2$", "steps": ["Primo passaggio. $2x$", "Risultato."]}}
                for i in (0, 1)
            ],
        }
    )


def provider_label() -> str | None:
    return {"openai": current_app.config["AI_MODEL"], "fake": "simulato"}.get(current_app.config["AI_PROVIDER"])


def chat(system: str, user: str, json_mode: bool = True, usage: dict | None = None) -> str:
    """Una chiamata al provider. `usage`, se passato, accumula i token consumati (anche dei tentativi falliti)."""
    provider = current_app.config["AI_PROVIDER"]
    if provider == "openai":
        return _openai_chat(system, user, json_mode, usage)
    if provider == "fake":
        if usage is not None:
            _add_usage(usage, {})
        return _fake_chat(system, user)
    raise AiError("Il servizio AI non è configurato.")


def parse_model_json(raw: str, schema: type[BaseModel]) -> BaseModel:
    """Come parseModelJson del desktop: tollera ```json e testo attorno all'oggetto."""
    text = raw.strip().removeprefix("```json").removeprefix("```").removesuffix("```").strip()
    start, end = text.find("{"), text.rfind("}")
    if start >= 0 and end > start:
        text = text[start : end + 1]
    return schema.model_validate_json(text)


def generate(kind: str, user: str, usage: dict | None = None) -> BaseModel:
    if kind in SOLVER_KINDS:
        system, schema = SOLVER_KINDS[kind]
        return _generate(system, schema, user, usage)
    if kind not in KINDS:
        raise AiError("Tipo di generazione sconosciuto.")
    system, schema, _ = KINDS[kind]
    result = _generate(system, schema, user, usage)
    if kind == "exercise_set":
        # Seconda chiamata solo per il test: un prompt si concentra sulle spiegazioni, l'altro sulle domande.
        result.exercises = _generate(prompts.QUIZ_SYSTEM, Quiz, prompts.quiz_user(user, result), usage).questions
    return result


def _generate(system: str, schema: type[BaseModel], user: str, usage: dict | None) -> BaseModel:
    """Un tentativo più una riparazione mostrando al modello l'errore di validazione, come il desktop."""
    raw = chat(system, user, usage=usage)
    try:
        return parse_model_json(raw, schema)
    except ValidationError as e:
        log.info("%s: risposta non valida, ritento con riparazione", schema.__name__)
        raw = chat(system, user + "\n\n" + prompts.repair(raw, str(e)[:2000]), usage=usage)
    try:
        return parse_model_json(raw, schema)
    except ValidationError:
        raise AiError("La risposta dell'AI non era nel formato atteso. Riprova.") from None


# ---------- coda ----------


async def latest_jobs(lesson: Lesson) -> dict[str, AiJob]:
    jobs = (await db().scalars(select(AiJob).where(AiJob.lesson_id == lesson.id).order_by(AiJob.created_at))).all()
    return {job.kind: job for job in jobs}


async def _enqueue(user, kind: str, digest: str, target: dict, force: bool = False) -> AiJob:
    """Coda comune a lezioni, materiali ed esercizi: un solo target per job (vedi CHECK su ai_jobs)."""
    if current_app.config["AI_PROVIDER"] not in ("openai", "fake"):
        raise AiError("Il servizio AI non è configurato.")
    filters = [AiJob.kind == kind, *(getattr(AiJob, name) == value for name, value in target.items())]
    # Un doppio clic non crea due generazioni: prima il job attivo, poi il risultato già pronto per lo stesso testo.
    existing = await db().scalar(
        select(AiJob).where(*filters, AiJob.status.in_(("queued", "running"))).order_by(AiJob.created_at.desc()).limit(1)
    )
    if existing:
        return existing
    if not force:
        existing = await db().scalar(
            select(AiJob)
            .where(*filters, AiJob.status == "ready", AiJob.source_hash == digest)
            .order_by(AiJob.created_at.desc())
            .limit(1)
        )
        if existing:
            return existing
    await check_quota(user)
    job = AiJob(user_id=user.id, kind=kind, status="queued", source_hash=digest, **target)
    db().add(job)
    try:
        await db().commit()
    except IntegrityError:
        # Due richieste contemporanee: l'indice unico parziale ne lascia passare una sola.
        await db().rollback()
        return await db().scalar(
            select(AiJob).where(*filters, AiJob.status.in_(("queued", "running"))).order_by(AiJob.created_at.desc()).limit(1)
        )
    return job


async def enqueue(user, lesson: Lesson, kind: str) -> AiJob:
    """Accoda una generazione, o restituisce quella attiva / quella già pronta per gli stessi appunti."""
    if kind not in KINDS:
        raise AiError("Tipo di generazione sconosciuto.")
    if not lesson.notes.strip():
        raise AiError("Aggiungi prima degli appunti alla lezione: servono per generare.")
    return await _enqueue(user, kind, source_hash(lesson, kind), {"lesson_id": lesson.id})


async def enqueue_material(user, material: Material) -> AiJob:
    """Estrae gli esercizi da un file del corso (una generazione per file, riusata finché il testo è lo stesso)."""
    if not (material.extracted_text or "").strip():
        raise AiError("Questo file non ha testo estraibile: aggiungi l'esercizio a mano.")
    return await _enqueue(user, "exercise_extract", material_source_hash(material), {"material_id": material.id})


async def enqueue_exercise(user, exercise: Exercise, force: bool = False) -> AiJob:
    """Prepara la risoluzione guidata di un esercizio. `force` rigenera ignorando la guida già pronta."""
    return await _enqueue(user, "exercise_guide", exercise_source_hash(exercise), {"exercise_id": exercise.id}, force)


async def _claim() -> AiJob | None:
    job = await db().scalar(
        select(AiJob).where(AiJob.status == "queued").order_by(AiJob.created_at).limit(1).with_for_update(skip_locked=True)
    )
    if job:
        job.status = "running"
        await db().commit()
    return job


async def _store_result(
    job: AiJob, result: BaseModel, *, course_id, lesson_id=None, material_id=None, citations_data=None
) -> None:
    data = result.model_dump()
    if job.kind == "exercise_guide":
        data["citations"] = citations_data or []
    job.result = data
    if job.kind == "study_pack":
        # Le flashcard AI mai ripassate della lezione vengono sostituite, quelle già studiate restano.
        await db().execute(
            delete(Flashcard).where(Flashcard.lesson_id == lesson_id, Flashcard.source == "ai", Flashcard.review_count == 0)
        )
        db().add_all(
            Flashcard(course_id=course_id, lesson_id=lesson_id, front=f.front[:1000], back=f.back[:2000],
                      tags=f.tags, difficulty=f.difficulty, source="ai")
            for f in result.flashcards
        )
    elif job.kind == "exercise_extract":
        material = await db().get(Material, material_id)
        if material is None:
            raise AiError("Il materiale è stato eliminato.")
        exercises = [
            Exercise(
                course_id=material.course_id, material_id=material_id, lesson_id=material.lesson_id,
                title=item.title[:200], statement=item.statement, topic=(item.topic or "")[:120] or None,
                difficulty=item.difficulty, source_label=(item.sourceLabel or material.title)[:300], position=position,
            )
            for position, item in enumerate(result.exercises)
        ]
        if exercises:
            # Una nuova estrazione (es. dopo un cambio di schema) sostituisce gli esercizi dello stesso file.
            # Se il modello non ne trova, quelli esistenti restano: meglio non perdere lavoro dell'utente.
            await db().execute(delete(Exercise).where(Exercise.material_id == material_id))
            db().add_all(exercises)
        # Gli esercizi sono righe vere: nel job basta il conteggio, non serve duplicare i testi nel JSON.
        job.result = {"extracted": len(exercises)}


async def process_next() -> bool:
    """Esegue un job in coda. False se la coda è vuota."""
    job = await _claim()
    if job is None:
        return False
    job_id, usage = job.id, {}
    course_id = lesson_id = material_id = exercise_id = None
    citations_data = None
    try:
        if job.kind in KINDS:
            lesson = await db().get(Lesson, job.lesson_id)
            if lesson is None:
                raise AiError("La lezione è stata eliminata.")
            course_id, lesson_id = lesson.course_id, lesson.id
            user_prompt = KINDS[job.kind][2](lesson.course, lesson)
        elif job.kind == "exercise_extract":
            material = await db().get(Material, job.material_id)
            course = await db().get(Course, material.course_id) if material else None
            if material is None or course is None:
                raise AiError("Il materiale è stato eliminato.")
            course_id, material_id = material.course_id, material.id
            user_prompt = prompts.exercise_extract_user(course, material)
        elif job.kind == "exercise_guide":
            exercise = await db().get(Exercise, job.exercise_id)
            course = await db().get(Course, exercise.course_id) if exercise else None
            if exercise is None or course is None:
                raise AiError("L'esercizio è stato eliminato.")
            course_id, exercise_id = exercise.course_id, exercise.id
            # Import locale: rag importa ai a livello di modulo (ciclo evitato qui).
            from .. import rag

            query = rag.sanitize_query(f"{exercise.topic or ''} {exercise.title} {exercise.statement}")
            chunks = await rag.search(
                course_id, query, prefer_lesson_id=exercise.lesson_id, exclude_material_id=exercise.material_id
            )
            if not chunks:
                fallback = rag.sanitize_query(f"{exercise.topic or ''} {exercise.title}")
                chunks = await rag.search(
                    course_id, fallback, prefer_lesson_id=exercise.lesson_id, exclude_material_id=exercise.material_id
                )
            citations_data = rag.citations(chunks)
            user_prompt = prompts.exercise_guide_user(course, exercise, rag.context_block(chunks))
        else:
            raise AiError("Tipo di generazione sconosciuto.")
        # Chiude la transazione: la chiamata al provider può durare minuti e non deve tenere lock o connessioni.
        await db().commit()
        # Chiamata HTTP bloccante (urllib): in un thread, il contesto dell'app viene copiato.
        result = await asyncio.to_thread(generate, job.kind, user_prompt, usage)
        # Il target può essere stato cancellato durante la chiamata: la cascata ha già eliminato il job.
        if job.kind in KINDS:
            alive = await db().scalar(select(Lesson.id).where(Lesson.id == lesson_id))
        elif job.kind == "exercise_extract":
            alive = await db().scalar(select(Material.id).where(Material.id == material_id))
        else:
            alive = await db().scalar(select(Exercise.id).where(Exercise.id == exercise_id))
        if alive is None:
            return True
        await _store_result(
            job, result, course_id=course_id, lesson_id=lesson_id, material_id=material_id,
            citations_data=citations_data,
        )
        job.status, job.model = "ready", provider_label()
    except AiError as e:
        await db().rollback()
        job = await db().get(AiJob, job_id)
        if job is None:
            return True
        job.status, job.error = "failed", str(e)
    except IntegrityError:
        # Target cancellato nella finestra di gara: anche il job è stato eliminato a cascata.
        await db().rollback()
        return True
    except Exception:
        await db().rollback()
        job = await db().get(AiJob, job_id)
        if job is None:
            return True
        log.exception("job AI %s fallito", job_id)
        job.status, job.error = "failed", "Si è verificato un errore imprevisto."
    # Anche le generazioni fallite hanno un costo: i token si salvano comunque.
    job.usage = usage or None
    await db().commit()
    return True


async def fail_stale_jobs() -> int:
    """Job rimasti 'running' dopo un crash del worker: segnati falliti così l'utente può riprovare."""
    res = await db().execute(
        update(AiJob)
        .where(AiJob.status == "running", AiJob.updated_at < utcnow() - STALE_AFTER)
        .values(status="failed", error="Generazione interrotta. Riprova.", updated_at=utcnow())
    )
    await db().commit()
    return res.rowcount


async def run_worker(app, idle_sleep: float = 1.0) -> None:
    log.info("worker AI avviato (provider=%s)", app.config["AI_PROVIDER"] or "nessuno")
    last_sweep = 0.0
    loop = asyncio.get_running_loop()
    while True:
        # Un app context (e quindi una sessione del database) nuovo per ogni giro.
        async with app.app_context():
            try:
                if loop.time() - last_sweep > 60:
                    await fail_stale_jobs()
                    last_sweep = loop.time()
                busy = await process_next()
            except Exception:
                log.exception("errore del worker AI")
                busy = False
        if not busy:
            await asyncio.sleep(idle_sleep)
