"""Esercizi guidati: estrazione dai file del corso, risoluzione AI a passaggi ed editor LaTeX.

La guida è un job `exercise_guide` (ai_jobs.result); i progressi e le bozze stanno in ai_jobs.progress.
Il server non manda al browser hint, passaggio svolto o soluzione finale prima che siano sbloccati.
"""

import uuid

from quart import Blueprint, abort, flash, g, redirect, render_template, request, url_for
from sqlalchemy import delete, func, select

from .. import ai
from ..courses import COURSE_TABS, FormError, _int, get_course
from ..db import db
from ..models import MATERIAL_TYPES, AiJob, Exercise, Material, utcnow
from ..web import MATH_CSP, login_required

bp = Blueprint("solver", __name__, url_prefix="/courses")

STATEMENT_MAX = 20_000
DRAFT_MAX = 4_000
ACTIVE = ("queued", "running")


@bp.after_request
async def _math_csp(response):
    # KaTeX ha bisogno degli attributi style; gli script restano limitati a 'self'.
    response.headers["Content-Security-Policy"] = MATH_CSP
    return response


# ---------- helper ----------


def _clean_text(form, name: str, max_len: int, required: bool = False, label: str = "") -> str | None:
    """Testo del form senza NUL (Postgres li rifiuta) e con i limiti del modello."""
    value = form.get(name, "").replace("\x00", "").strip()
    if required and not value:
        raise FormError(f"{label} è obbligatorio.")
    if len(value) > max_len:
        raise FormError(f"{label} può avere al massimo {max_len} caratteri.")
    return value or None


async def _get_exercise(course_id: uuid.UUID, exercise_id: uuid.UUID):
    course = await get_course(course_id)
    exercise = await db().scalar(select(Exercise).where(Exercise.id == exercise_id, Exercise.course_id == course.id))
    if exercise is None:
        abort(404)
    return course, exercise


async def _guide_jobs(exercise: Exercise) -> list[AiJob]:
    query = (
        select(AiJob)
        .where(AiJob.exercise_id == exercise.id, AiJob.kind == "exercise_guide")
        .order_by(AiJob.created_at)
    )
    return list(await db().scalars(query))


def _latest_ready(jobs: list[AiJob]) -> AiJob | None:
    return next((job for job in reversed(jobs) if job.status == "ready"), None)


def _latest_active(jobs: list[AiJob]) -> AiJob | None:
    return next((job for job in reversed(jobs) if job.status in ACTIVE), None)


def _latest_failed(jobs: list[AiJob]) -> AiJob | None:
    return next((job for job in reversed(jobs) if job.status == "failed"), None)


async def _ready_guide(exercise: Exercise) -> AiJob:
    ready = _latest_ready(await _guide_jobs(exercise))
    if ready is None:
        abort(404)
    return ready


def _step(guide: dict, step_id: str) -> dict:
    step = next((s for s in guide.get("steps") or [] if s["id"] == step_id), None)
    if step is None:
        abort(404)
    return step


def _with_draft(job: AiJob, step_id: str, raw: str) -> None:
    progress = {**(job.progress or {})}
    drafts = {**(progress.get("drafts") or {})}
    drafts[step_id] = (raw or "").replace("\x00", "")[:DRAFT_MAX]
    progress["drafts"] = drafts
    # Nuovo dizionario, non modifica sul posto: SQLAlchemy salva una colonna JSONB solo se viene riassegnata.
    job.progress = progress


def _add(progress: dict, name: str, step_id: str) -> None:
    values = list(progress.get(name) or [])
    if step_id not in values:
        values.append(step_id)
    progress[name] = values


def _visible_guide(job: AiJob) -> dict:
    """Solo i campi sbloccati: hint, spiegazione, risultato e risposta non finiscono nell'HTML prima del tempo."""
    guide = job.result or {}
    progress = job.progress or {}
    done = set(progress.get("done") or [])
    hints = set(progress.get("hints") or [])
    revealed = set(progress.get("revealed") or [])
    drafts = progress.get("drafts") or {}
    steps = []
    for step in guide.get("steps") or []:
        sid = step["id"]
        steps.append({
            "id": sid, "title": step["title"], "goal": step["goal"], "done": sid in done,
            "hinted": sid in hints, "revealed": sid in revealed, "draft": drafts.get(sid, ""),
            "hint": step["hint"] if sid in hints else None,
            "explanation": step["explanation"] if sid in revealed else None,
            "formula": (step.get("formula") or "") if sid in revealed else None,
            "result": step["result"] if sid in revealed else None,
            "commonMistake": step.get("commonMistake") if sid in revealed else None,
        })
    done_count = sum(1 for step in steps if step["done"])
    return {
        "title": guide.get("title", "Risoluzione"),
        "approach": guide.get("approach", ""),
        "prerequisites": guide.get("prerequisites") or [],
        "missingContext": guide.get("missingContext") or [],
        "citations": guide.get("citations") or [],
        "answer": guide.get("answer") if progress.get("answer_revealed") else None,
        "steps": steps,
        "done_count": done_count,
        "total": len(steps),
        "all_done": bool(steps) and done_count == len(steps),
    }


def _guide_info(jobs: list[AiJob]) -> dict:
    ready = _latest_ready(jobs)
    progress = (ready.progress or {}) if ready else {}
    steps = (ready.result or {}).get("steps", []) if ready else []
    done = set(progress.get("done") or [])
    return {
        "ready": ready,
        "active": _latest_active(jobs),
        "failed": _latest_failed(jobs) if ready is None else None,
        "done": sum(1 for step in steps if step["id"] in done),
        "total": len(steps),
    }


# ---------- pagine ----------


@bp.get("/<uuid:course_id>/exercises")
@login_required
async def index(course_id):
    course = await get_course(course_id)
    materials = list(await db().scalars(
        select(Material).where(Material.course_id == course.id).order_by(Material.created_at.desc())
    ))
    exercises = list(await db().scalars(
        select(Exercise).where(Exercise.course_id == course.id).order_by(Exercise.position, Exercise.created_at)
    ))
    material_ids = [m.id for m in materials]
    exercise_ids = [e.id for e in exercises]
    extract_jobs = list(await db().scalars(
        select(AiJob)
        .where(AiJob.material_id.in_(material_ids), AiJob.kind == "exercise_extract")
        .order_by(AiJob.created_at)
    )) if material_ids else []
    guide_jobs = list(await db().scalars(
        select(AiJob)
        .where(AiJob.exercise_id.in_(exercise_ids), AiJob.kind == "exercise_guide")
        .order_by(AiJob.created_at)
    )) if exercise_ids else []
    latest_extract = {job.material_id: job for job in extract_jobs}
    jobs_by_exercise: dict[uuid.UUID, list[AiJob]] = {}
    for job in guide_jobs:
        jobs_by_exercise.setdefault(job.exercise_id, []).append(job)
    by_material: dict[uuid.UUID | None, list[Exercise]] = {}
    for exercise in exercises:
        by_material.setdefault(exercise.material_id, []).append(exercise)
    materials_view = [
        {
            "material": material, "job": latest_extract.get(material.id),
            "count": len(by_material.get(material.id, [])),
            "has_text": bool((material.extracted_text or "").strip()),
            "is_exercise": material.material_type == "exercise",
            # Dopo un cambio di versione dello schema l'estrazione va rifatta; il pulsante resta disponibile.
            "outdated": bool(latest_extract.get(material.id))
            and latest_extract[material.id].status == "ready"
            and latest_extract[material.id].source_hash != ai.material_source_hash(material),
        }
        for material in materials
    ]
    return await render_template(
        "solver/index.html",
        course=course, tabs=COURSE_TABS,
        exercise_materials=[m for m in materials_view if m["is_exercise"]],
        other_materials=[
            m for m in materials_view
            if not m["is_exercise"] and (m["has_text"] or m["job"] or m["count"])
        ],
        exercises_by_material=by_material,
        manual_exercises=by_material.get(None, []),
        guide_info={exercise.id: _guide_info(jobs_by_exercise.get(exercise.id, [])) for exercise in exercises},
        active_extract=any(job.status in ACTIVE for job in extract_jobs),
        material_types=MATERIAL_TYPES,
        ai_label=ai.provider_label(), quota=await ai.quota(g.user),
    )


@bp.post("/<uuid:course_id>/exercises/materials/<uuid:material_id>/extract")
@login_required
async def extract(course_id, material_id):
    course = await get_course(course_id)
    material = await db().scalar(select(Material).where(Material.id == material_id, Material.course_id == course.id))
    if material is None:
        abort(404)
    try:
        job = await ai.enqueue_material(g.user, material)
    except ai.AiError as e:
        await flash(str(e), "error")
    else:
        if job.status == "ready":
            await flash("Questo file è già stato estratto.", "info")
        elif job.status == "running":
            await flash("L'estrazione di questo file è già in corso.", "info")
        else:
            await flash("Estrazione in coda: gli esercizi compariranno tra poco.", "success")
    return redirect(url_for("solver.index", course_id=course.id))


@bp.post("/<uuid:course_id>/exercises/new")
@login_required
async def new(course_id):
    course = await get_course(course_id)
    form = await request.form
    try:
        title = _clean_text(form, "title", 200, required=True, label="Il titolo")
        statement = _clean_text(form, "statement", STATEMENT_MAX, required=True, label="Il testo dell'esercizio")
        topic = _clean_text(form, "topic", 120, label="L'argomento")
        difficulty = _int(form, "difficulty", 1, 5, "La difficoltà", default=3)
    except FormError as e:
        await flash(str(e), "error")
        return redirect(url_for("solver.index", course_id=course.id))
    position = (await db().scalar(select(func.max(Exercise.position)).where(Exercise.course_id == course.id)) or 0) + 1
    exercise = Exercise(
        course_id=course.id, title=title, statement=statement, topic=topic, difficulty=difficulty,
        source_label="Aggiunto manualmente", position=position,
    )
    db().add(exercise)
    course.updated_at = utcnow()
    await db().commit()
    await flash("Esercizio aggiunto", "success")
    return redirect(url_for("solver.exercise", course_id=course.id, exercise_id=exercise.id))


@bp.get("/<uuid:course_id>/exercises/<uuid:exercise_id>")
@login_required
async def exercise(course_id, exercise_id):
    course, exercise = await _get_exercise(course_id, exercise_id)
    jobs = await _guide_jobs(exercise)
    ready = _latest_ready(jobs)
    active = _latest_active(jobs)
    view = _visible_guide(ready) if ready else None
    current = current_number = None
    if view and view["steps"]:
        requested = request.args.get("step")
        ids = [step["id"] for step in view["steps"]]
        if requested not in ids:
            requested = next((step["id"] for step in view["steps"] if not step["done"]), ids[-1])
        current_number = ids.index(requested) + 1
        current = next(step for step in view["steps"] if step["id"] == requested)
    return await render_template(
        "solver/exercise.html",
        course=course, exercise=exercise, tabs=COURSE_TABS,
        guide=view, current=current, current_number=current_number, guide_job=ready, active_job=active,
        failed_job=_latest_failed(jobs) if ready is None else None,
        ai_label=ai.provider_label(), quota=await ai.quota(g.user),
    )


@bp.post("/<uuid:course_id>/exercises/<uuid:exercise_id>/guide")
@login_required
async def guide(course_id, exercise_id):
    course, exercise = await _get_exercise(course_id, exercise_id)
    force = bool((await request.form).get("force"))
    try:
        job = await ai.enqueue_exercise(g.user, exercise, force)
    except ai.AiError as e:
        await flash(str(e), "error")
    else:
        if job.status == "ready" and not force:
            await flash("La guida è già pronta per questo esercizio.", "info")
        elif job.status in ACTIVE:
            await flash(
                "Rigenerazione in coda: i progressi ripartiranno da zero quando sarà pronta." if force
                else "La guida è già in preparazione.",
                "info",
            )
        else:
            await flash("Risoluzione guidata in coda: comparirà tra poco.", "success")
    return redirect(url_for("solver.exercise", course_id=course.id, exercise_id=exercise.id))


# ---------- passaggi ----------


@bp.post("/<uuid:course_id>/exercises/<uuid:exercise_id>/steps/<step_id>/draft")
@login_required
async def draft(course_id, exercise_id, step_id):
    course, exercise = await _get_exercise(course_id, exercise_id)
    job = await _ready_guide(exercise)
    _step(job.result or {}, step_id)
    _with_draft(job, step_id, (await request.form).get("draft", ""))
    await db().commit()
    if request.headers.get("X-Requested-With") == "fetch":
        return {"saved": True}
    return redirect(url_for("solver.exercise", course_id=course.id, exercise_id=exercise.id, step=step_id))


@bp.post("/<uuid:course_id>/exercises/<uuid:exercise_id>/steps/<step_id>/<action>")
@login_required
async def step_action(course_id, exercise_id, step_id, action):
    if action not in ("hint", "reveal", "done"):
        abort(404)
    course, exercise = await _get_exercise(course_id, exercise_id)
    job = await _ready_guide(exercise)
    _step(job.result or {}, step_id)
    _with_draft(job, step_id, (await request.form).get("draft", ""))
    progress = dict(job.progress or {})
    if action == "hint":
        _add(progress, "hints", step_id)
    elif action == "reveal":
        _add(progress, "revealed", step_id)
    else:
        _add(progress, "done", step_id)
    job.progress = progress
    await db().commit()
    next_step = step_id
    if action == "done":
        ids = [step["id"] for step in job.result["steps"]]
        done = set(progress.get("done") or [])
        next_step = next((sid for sid in ids[ids.index(step_id) + 1 :] if sid not in done), None)
        if next_step is None:
            next_step = next((sid for sid in ids if sid not in done), step_id)
    return redirect(url_for("solver.exercise", course_id=course.id, exercise_id=exercise.id, step=next_step))


@bp.post("/<uuid:course_id>/exercises/<uuid:exercise_id>/answer")
@login_required
async def answer(course_id, exercise_id):
    course, exercise = await _get_exercise(course_id, exercise_id)
    job = await _ready_guide(exercise)
    progress = dict(job.progress or {})
    steps = job.result.get("steps") or []
    done = set(progress.get("done") or [])
    if steps and all(step["id"] in done for step in steps):
        progress["answer_revealed"] = True
        job.progress = progress
        await db().commit()
    else:
        await flash("Completa prima tutti i passaggi: poi potrai confrontare la soluzione finale.", "error")
    return redirect(url_for("solver.exercise", course_id=course.id, exercise_id=exercise.id))


@bp.post("/<uuid:course_id>/exercises/<uuid:exercise_id>/restart")
@login_required
async def restart(course_id, exercise_id):
    course, exercise = await _get_exercise(course_id, exercise_id)
    job = await _ready_guide(exercise)
    job.progress = {}
    await db().commit()
    await flash("Progressi azzerati: puoi rifare l'esercizio da capo.", "info")
    return redirect(url_for("solver.exercise", course_id=course.id, exercise_id=exercise.id))


@bp.post("/<uuid:course_id>/exercises/<uuid:exercise_id>/delete")
@login_required
async def delete_exercise(course_id, exercise_id):
    course, exercise = await _get_exercise(course_id, exercise_id)
    material_id = exercise.material_id
    await db().delete(exercise)
    await db().flush()
    # Eliminato l'ultimo esercizio di un file, il job di estrazione sparisce e il file torna estraibile.
    if material_id is not None and (await db().scalar(
        select(Exercise.id).where(Exercise.material_id == material_id).limit(1)
    )) is None:
        await db().execute(
            delete(AiJob).where(AiJob.material_id == material_id, AiJob.kind == "exercise_extract")
        )
    course.updated_at = utcnow()
    await db().commit()
    await flash("Esercizio eliminato", "success")
    return redirect(url_for("solver.index", course_id=course.id))
