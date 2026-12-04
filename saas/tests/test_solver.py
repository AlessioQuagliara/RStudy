import uuid

from sqlalchemy import func, select

from app import ai
from app.ai import prompts
from app.db import db
from app.models import AiJob, Exercise, Material

from .conftest import register
from .test_ai import _run_worker, ai_app  # noqa: F401  ai_app è una fixture
from .test_courses import _create_course, _create_lesson
from .test_materials import _upload as _upload_material
from .test_settings import _upload as _upload_backup

NOTES = "Calcola il limite di sin(x)/x: il limite notevole vale 1. TEOREMA-DEL-CONFRONTO."
EXERCISES = b"""Esame di Analisi 1
1. Calcolare lim_{x->0} sin(x)/x.
2. Studiare f(x)=x^2.
"""
MATH_CSP_FRAGMENT = "style-src 'self' 'unsafe-inline'; script-src 'self';"
SECRETS = ("SUGGERIMENTO SEGRETO", "SPIEGAZIONE SEGRETA", "RISULTATO SEGRETO 1", "ERRORE SEGRETO", "RISPOSTA FINALE SEGRETA")


async def _setup(client):
    await register(client)
    course_id = await _create_course(client)
    lesson_id = await _create_lesson(client, course_id)
    form = {"title": "Limiti", "status": "draft", "lesson_date": "", "notes": NOTES}
    assert (await client.post(f"/courses/{course_id}/lessons/{lesson_id}", form=form)).status_code == 302
    await _upload_material(
        client, f"/courses/{course_id}/materials", ("esame.txt", EXERCISES),
        material_type="exercise", lesson_id=lesson_id,
    )
    return course_id, lesson_id


async def _material_id(app, course_id):
    async with app.app_context():
        return await db().scalar(select(Material.id).where(Material.course_id == uuid.UUID(course_id)))


async def _extract(client, app, course_id):
    material_id = await _material_id(app, course_id)
    response = await client.post(f"/courses/{course_id}/exercises/materials/{material_id}/extract")
    assert response.status_code == 302
    await _run_worker(app)
    return material_id


async def _exercise_id(app, course_id):
    async with app.app_context():
        return await db().scalar(
            select(Exercise.id).where(Exercise.course_id == uuid.UUID(course_id)).order_by(Exercise.position, Exercise.created_at)
        )


async def test_extract_exercises(ai_app, db_client):  # noqa: F811
    course_id, lesson_id = await _setup(db_client)
    page = await (await db_client.get(f"/courses/{course_id}/exercises")).get_data(as_text=True)
    assert "Estrai esercizi" in page and "esame" in page and "Aggiungi un esercizio" in page
    assert (await db_client.get(f"/courses/{course_id}?tab=exercises")).status_code == 302

    material_id = await _extract(db_client, ai_app, course_id)
    page = await (await db_client.get(f"/courses/{course_id}/exercises")).get_data(as_text=True)
    assert "Esercizio simulato 1" in page and "Esercizio simulato 2" in page
    async with ai_app.app_context():
        exercises = (await db().scalars(select(Exercise).order_by(Exercise.position, Exercise.created_at))).all()
        assert [(e.title, e.position) for e in exercises] == [("Esercizio simulato 1", 0), ("Esercizio simulato 2", 1)]
        assert all(e.material_id == material_id and str(e.lesson_id) == lesson_id for e in exercises)
        job = await db().scalar(select(AiJob).where(AiJob.kind == "exercise_extract"))
        assert job.result == {"extracted": 2}

    # Un secondo clic riusa il risultato: nessun esercizio duplicato.
    await db_client.post(f"/courses/{course_id}/exercises/materials/{material_id}/extract")
    page = await (await db_client.get(f"/courses/{course_id}/exercises")).get_data(as_text=True)
    assert "Questo file è già stato estratto." in page
    async with ai_app.app_context():
        assert await db().scalar(select(func.count()).select_from(Exercise)) == 2


async def test_guided_steps_and_hidden_solutions(ai_app, db_client):  # noqa: F811
    course_id, _ = await _setup(db_client)
    await _extract(db_client, ai_app, course_id)
    exercise_id = await _exercise_id(ai_app, course_id)
    base = f"/courses/{course_id}/exercises/{exercise_id}"

    page = await (await db_client.get(base)).get_data(as_text=True)
    assert "Prepara la guida" in page and "Calcola $\\lim" in page
    assert (await db_client.post(f"{base}/guide")).status_code == 302
    page = await (await db_client.get(base)).get_data(as_text=True)
    assert 'http-equiv="refresh"' in page and "in coda" in page
    await _run_worker(ai_app)

    response = await db_client.get(base)
    page = await response.get_data(as_text=True)
    assert "Obiettivo del primo passaggio." in page and "Passaggio 1:" in page and "Riconosci la forma" in page
    assert "Appunti — Lezione 1: Limiti" in page  # citazione dal contesto RAG
    assert "data-math-input" in page and "katex.min.css" in page
    assert MATH_CSP_FRAGMENT in response.headers["Content-Security-Policy"]
    for secret in SECRETS:
        assert secret not in page

    # Suggerimento: compare solo lui, non la spiegazione.
    await db_client.post(f"{base}/steps/s1/hint", form={"draft": "$x$"})
    page = await (await db_client.get(base)).get_data(as_text=True)
    assert "SUGGERIMENTO SEGRETO" in page and "SPIEGAZIONE SEGRETA" not in page and "$x$" in page

    # Passaggio svolto: spiegazione, formula e risultato, ma non la soluzione finale.
    await db_client.post(f"{base}/steps/s1/reveal", form={"draft": "$x$"})
    page = await (await db_client.get(base)).get_data(as_text=True)
    assert "SPIEGAZIONE SEGRETA" in page and "RISULTATO SEGRETO 1" in page and "ERRORE SEGRETO" in page
    assert "RISPOSTA FINALE SEGRETA" not in page

    # Autosave via fetch: JSON e bozza persistita.
    response = await db_client.post(
        f"{base}/steps/s1/draft", form={"draft": "$y$"}, headers={"X-Requested-With": "fetch"}
    )
    assert (await response.get_json()) == {"saved": True}
    async with ai_app.app_context():
        job = await db().scalar(select(AiJob).where(AiJob.kind == "exercise_guide"))
        assert job.progress["drafts"]["s1"] == "$y$"

    # "Ho finito" passa al secondo passaggio e salva la bozza inviata dal form.
    response = await db_client.post(f"{base}/steps/s1/done", form={"draft": "$y$"})
    assert response.headers["Location"].endswith("step=s2")
    page = await (await db_client.get(base)).get_data(as_text=True)
    assert "Obiettivo del secondo passaggio." in page

    # La soluzione finale non si sblocca prima di aver completato i passaggi.
    await db_client.post(f"{base}/answer")
    page = await (await db_client.get(base)).get_data(as_text=True)
    assert "Completa prima tutti i passaggi" in page
    assert "RISPOSTA FINALE SEGRETA" not in page

    await db_client.post(f"{base}/steps/s2/done", form={"draft": ""})
    page = await (await db_client.get(base)).get_data(as_text=True)
    assert "Esercizio completato" in page and "RISPOSTA FINALE SEGRETA" not in page
    await db_client.post(f"{base}/answer")
    page = await (await db_client.get(base)).get_data(as_text=True)
    assert "RISPOSTA FINALE SEGRETA" in page

    # "Rifai" azzera anche le bozze.
    await db_client.post(f"{base}/restart")
    page = await (await db_client.get(base)).get_data(as_text=True)
    assert "0/2 passaggi" in page and "RISPOSTA FINALE SEGRETA" not in page
    async with ai_app.app_context():
        assert not (await db().scalar(select(AiJob).where(AiJob.kind == "exercise_guide"))).progress

    # Eliminando gli esercizi il job di estrazione sparisce solo con l'ultimo.
    await db_client.post(f"{base}/delete")
    async with ai_app.app_context():
        assert await db().scalar(select(func.count()).select_from(Exercise)) == 1
        assert await db().scalar(select(func.count()).select_from(AiJob).where(AiJob.kind == "exercise_extract")) == 1
        other_id = await db().scalar(select(Exercise.id))
    await db_client.post(f"/courses/{course_id}/exercises/{other_id}/delete")
    async with ai_app.app_context():
        assert await db().scalar(select(func.count()).select_from(Exercise)) == 0
        assert await db().scalar(select(func.count()).select_from(AiJob)) == 0
    page = await (await db_client.get(f"/courses/{course_id}/exercises")).get_data(as_text=True)
    assert "Estrai esercizi" in page


async def test_manual_exercise(db_app, db_client):
    await register(db_client)
    course_id = await _create_course(db_client)
    page = await (await db_client.get(f"/courses/{course_id}/exercises")).get_data(as_text=True)
    assert "Nessun esercizio" in page and "Aggiungi un esercizio" in page

    response = await db_client.post(
        f"/courses/{course_id}/exercises/new",
        form={"title": "Limite a mano", "statement": "Calcola $\\lim_{x\\to 0} \\frac{1}{x}$", "topic": "Limiti", "difficulty": "2"},
    )
    assert response.status_code == 302 and "/exercises/" in response.headers["Location"]
    page = await (await db_client.get(response.headers["Location"])).get_data(as_text=True)
    assert "Limite a mano" in page and "Calcola $\\lim" in page and "Aggiunto manualmente" in page

    await db_client.post(f"/courses/{course_id}/exercises/new", form={"title": "Senza testo", "statement": "   "})
    async with db_app.app_context():
        assert await db().scalar(select(func.count()).select_from(Exercise)) == 1


async def test_katex_on_existing_tabs_and_solver(ai_app, db_client):  # noqa: F811
    ai_app.config["AI_DAILY_LIMIT"] = 20
    course_id, lesson_id = await _setup(db_client)
    notes_form = {"title": "Limiti", "status": "draft", "lesson_date": "", "notes": NOTES}

    await db_client.post(f"/courses/{course_id}/lessons/{lesson_id}", form={**notes_form, "generate": "study_pack"})
    await _run_worker(ai_app)
    response = await db_client.get(f"/courses/{course_id}/lessons/{lesson_id}?tab=ai")
    page = await response.get_data(as_text=True)
    assert "katex.min.css" in page and "dist/katex/katex.min.js" in page and "math.js" in page
    assert "data-math" in page and "$x^2$" in page
    assert MATH_CSP_FRAGMENT in response.headers["Content-Security-Policy"]

    # Flashcard (pulsante e scheda del corso) e percorso/test con gli stessi asset.
    response = await db_client.get("/flashcards/")
    assert "katex.min.css" in await response.get_data(as_text=True)
    response = await db_client.get(f"/courses/{course_id}?tab=flashcards")
    assert "katex.min.css" in await response.get_data(as_text=True)
    assert MATH_CSP_FRAGMENT in response.headers["Content-Security-Policy"]

    await db_client.post(f"/courses/{course_id}/lessons/{lesson_id}/generate", form={"kind": "exercise_set"})
    await _run_worker(ai_app)
    response = await db_client.get(f"/courses/{course_id}/lessons/{lesson_id}?tab=path")
    page = await response.get_data(as_text=True)
    assert "katex.min.css" in page and "data-math" in page
    assert MATH_CSP_FRAGMENT in response.headers["Content-Security-Policy"]
    page = await (await db_client.get(f"/courses/{course_id}/lessons/{lesson_id}?tab=path&topic=0")).get_data(as_text=True)
    assert "katex.min.css" in page and "data-math" in page

    response = await db_client.get(f"/courses/{course_id}/lessons/{lesson_id}/exercises")
    page = await response.get_data(as_text=True)
    assert "katex.min.css" in page and "data-math" in page
    assert MATH_CSP_FRAGMENT in response.headers["Content-Security-Policy"]

    # Anche la pagina dell'esercizio guidato.
    await _extract(db_client, ai_app, course_id)
    exercise_id = await _exercise_id(ai_app, course_id)
    await db_client.post(f"/courses/{course_id}/exercises/{exercise_id}/guide")
    await _run_worker(ai_app)
    response = await db_client.get(f"/courses/{course_id}/exercises/{exercise_id}")
    page = await response.get_data(as_text=True)
    assert "katex.min.css" in page and "data-math-input" in page
    assert MATH_CSP_FRAGMENT in response.headers["Content-Security-Policy"]


async def test_solver_backup_round_trip(ai_app, db_client):  # noqa: F811
    course_id, _ = await _setup(db_client)
    await _extract(db_client, ai_app, course_id)
    exercise_id = await _exercise_id(ai_app, course_id)
    base = f"/courses/{course_id}/exercises/{exercise_id}"
    await db_client.post(f"{base}/guide")
    await _run_worker(ai_app)
    await db_client.post(f"{base}/steps/s1/hint", form={"draft": "bozza backup"})
    await db_client.post(f"{base}/steps/s1/done", form={"draft": "bozza backup"})

    backup = await (await db_client.get("/settings/backup.json")).get_json()
    assert backup["webExercises"][0]["title"] == "Esercizio simulato 1"
    assert backup["webExerciseJobs"][0]["progress"]["done"] == ["s1"]
    assert all(job["kind"] != "exercise_guide" for job in backup["webAiJobs"])

    await db_client.post(f"{base}/delete")
    async with ai_app.app_context():
        assert await db().scalar(select(func.count()).select_from(Exercise)) == 1

    response = await _upload_backup(db_client, backup)
    assert response.headers["Location"] == "/settings/"
    page = await (await db_client.get(response.headers["Location"])).get_data(as_text=True)
    assert "Inclusi 2 esercizi guidati." in page
    async with ai_app.app_context():
        exercise = await db().get(Exercise, uuid.UUID(backup["webExercises"][0]["id"]))
        assert exercise is not None and exercise.statement == "Calcola $\\lim_{x\\to 0} \\frac{\\sin x}{x}$."
        job = await db().scalar(
            select(AiJob).where(AiJob.kind == "exercise_guide", AiJob.exercise_id == exercise.id)
        )
        assert job.progress["done"] == ["s1"] and job.progress["drafts"]["s1"] == "bozza backup"
        assert job.result["citations"]


async def test_guide_regeneration_resets_progress(ai_app, db_client):  # noqa: F811
    course_id, _ = await _setup(db_client)
    await _extract(db_client, ai_app, course_id)
    exercise_id = await _exercise_id(ai_app, course_id)
    base = f"/courses/{course_id}/exercises/{exercise_id}"
    await db_client.post(f"{base}/guide")
    await _run_worker(ai_app)
    await db_client.post(f"{base}/steps/s1/done", form={"draft": "lavoro fatto"})

    await db_client.post(f"{base}/guide", form={"force": "1"})
    await _run_worker(ai_app)
    page = await (await db_client.get(base)).get_data(as_text=True)
    assert "0/2 passaggi" in page and "lavoro fatto" not in page
    async with ai_app.app_context():
        jobs = (await db().scalars(select(AiJob).where(AiJob.kind == "exercise_guide").order_by(AiJob.created_at))).all()
        assert len(jobs) == 2 and jobs[0].progress["done"] == ["s1"] and not jobs[1].progress


async def test_solver_quota(ai_app, db_client):  # noqa: F811
    ai_app.config["AI_DAILY_LIMIT"] = 1
    course_id, _ = await _setup(db_client)
    await _extract(db_client, ai_app, course_id)
    exercise_id = await _exercise_id(ai_app, course_id)
    response = await db_client.post(f"/courses/{course_id}/exercises/{exercise_id}/guide")
    page = await (await db_client.get(response.headers["Location"])).get_data(as_text=True)
    assert "limite giornaliero" in page


async def test_guide_prompt_uses_lesson_context(ai_app, db_client, monkeypatch):  # noqa: F811
    course_id, _ = await _setup(db_client)
    await _extract(db_client, ai_app, course_id)
    exercise_id = await _exercise_id(ai_app, course_id)
    captured = {}
    original = ai.chat

    def fake_chat(system, user, json_mode=True, usage=None):
        if system == prompts.EXERCISE_GUIDE_SYSTEM:
            captured["user"] = user
        return original(system, user, json_mode, usage)

    monkeypatch.setattr(ai, "chat", fake_chat)
    await db_client.post(f"/courses/{course_id}/exercises/{exercise_id}/guide")
    await _run_worker(ai_app)
    assert "il limite notevole" in captured["user"]
    assert "[Fonte 1:" in captured["user"]
    # Il testo del file di origine resta fuori dal contesto: le spiegazioni vengono dalle lezioni.
    assert "Esame di Analisi 1" not in captured["user"]


async def test_solver_is_private(ai_app, db_client):  # noqa: F811
    course_id, _ = await _setup(db_client)
    await _extract(db_client, ai_app, course_id)
    exercise_id = await _exercise_id(ai_app, course_id)
    base = f"/courses/{course_id}/exercises/{exercise_id}"
    await db_client.post("/logout")
    await register(db_client, email="b@example.com")
    assert (await db_client.get(f"/courses/{course_id}/exercises")).status_code == 404
    assert (await db_client.get(base)).status_code == 404
    assert (await db_client.post(f"{base}/guide")).status_code == 404
    assert (await db_client.post(f"{base}/steps/s1/draft", form={"draft": "x"})).status_code == 404
    assert (await db_client.post(f"{base}/delete")).status_code == 404
