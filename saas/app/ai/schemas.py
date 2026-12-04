"""Forme JSON chieste al modello. Porting di lessonStudyPackSchema e exerciseSetModelResponseSchema del desktop."""

from typing import Annotated, Literal

from pydantic import BaseModel, Field, StringConstraints, field_validator, model_validator

NonEmpty = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]


class KeyPoint(BaseModel):
    title: str
    explanation: str


class OutlineTopic(BaseModel):
    topic: str
    subtopics: list[str]


class AiFlashcard(BaseModel):
    front: NonEmpty
    back: NonEmpty
    tags: list[str] = []
    difficulty: Literal["easy", "medium", "hard"]


class SelfCheckQuestion(BaseModel):
    question: str
    answer: str


class StudyPack(BaseModel):
    summary_markdown: str
    key_points: list[KeyPoint]
    study_outline: list[OutlineTopic]
    # Flowchart Mermaid per la scheda Schemi. Vuoto negli studi generati prima che il web lo chiedesse.
    mermaid_diagram: str = ""
    # Range 8-20 chiesto dal prompt; qui permissivi come il desktop: appunti scarni = meno flashcard.
    flashcards: list[AiFlashcard] = Field(min_length=1, max_length=30)
    self_check_questions: list[SelfCheckQuestion]


class _PathFields(BaseModel):
    """Legame dell'esercizio con il percorso di studio (schema v2): assenti nei set più vecchi."""

    stage: Literal["concetto", "applicazione", "collegamento"] | None = None
    # Indice in ExerciseSet.topics; uno fuori range viene ignorato.
    topicIndex: int | None = Field(None, ge=0)


class MultipleChoice(_PathFields):
    type: Literal["multiple_choice"]
    id: NonEmpty
    question: NonEmpty
    options: list[NonEmpty] = Field(min_length=4, max_length=4)
    correctAnswer: NonEmpty
    explanation: NonEmpty
    difficulty: int = Field(ge=1, le=5)

    @model_validator(mode="after")
    def _check_options(self):
        if len(set(self.options)) != len(self.options):
            raise ValueError("Le opzioni non possono contenere duplicati")
        if self.correctAnswer not in self.options:
            raise ValueError("correctAnswer deve essere una delle opzioni disponibili")
        return self


class OpenAnswer(_PathFields):
    """Solo nei percorsi salvati prima del test a crocette: si leggono (backup) ma il test li salta."""

    type: Literal["open_answer"]
    id: NonEmpty
    question: NonEmpty
    acceptedAnswers: list[NonEmpty] = Field(min_length=1)
    explanation: NonEmpty
    difficulty: int = Field(ge=1, le=5)


class WorkedExample(BaseModel):
    problem: NonEmpty
    steps: list[NonEmpty] = Field(min_length=1)


class Practice(BaseModel):
    question: NonEmpty
    solution: NonEmpty


class StudyTopic(BaseModel):
    """Un argomento del percorso di studio: spiegazione da tutor, regola, esempio svolto (studyTopicSchema)."""

    title: NonEmpty
    explanation: NonEmpty
    keyRule: NonEmpty
    example: WorkedExample
    commonMistake: str | None = None
    practice: Practice | None = None


class ExerciseSet(BaseModel):
    """Percorso di studio: argomenti da studiare e test che li verifica (EXERCISE_SET_SCHEMA_VERSION 2 del desktop)."""

    title: NonEmpty
    # Tolleranti come il desktop: senza argomenti resta comunque il test.
    topics: list[StudyTopic] = Field([], max_length=8)
    # Informazioni che mancano nella lezione, segnalate dal modello invece di inventarle.
    missingInfo: list[NonEmpty] = []
    # Domande del test: dalla v3 arrivano da una seconda chiamata (Quiz), il modello delle spiegazioni non le scrive.
    exercises: list[Annotated[MultipleChoice | OpenAnswer, Field(discriminator="type")]] = Field([], max_length=20)

    @model_validator(mode="after")
    def _unique_ids(self):
        _check_unique_ids(self.exercises)
        return self


class Quiz(BaseModel):
    """Test del percorso di studio: solo crocette, una domanda alla volta."""

    questions: list[MultipleChoice] = Field(min_length=3, max_length=20)

    @model_validator(mode="after")
    def _unique_ids(self):
        _check_unique_ids(self.questions)
        return self


def _check_unique_ids(items) -> None:
    if len({e.id for e in items}) != len(items):
        raise ValueError("Ogni id di esercizio deve essere unico")


# ---------- esercizi guidati ----------
# Un backslash singolo davanti a n/t/f/r/b diventa un carattere di controllo nel JSON: questi validator
# trasformano l'output corrotto in un errore di validazione, che il worker ripara con un secondo tentativo.

SlugId = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=40, pattern=r"^[A-Za-z0-9_-]+$")]
ExerciseStatement = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=20_000)]
ShortText = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=200)]
GoalText = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=1000)]
HintText = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=2000)]
ExplanationText = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=5000)]
AnswerText = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=5000)]


def _no_control(value: str | None) -> str | None:
    if value is not None and any(ord(c) < 32 and c != "\n" for c in value):
        raise ValueError("contiene caratteri di controllo: controlla i backslash di LaTeX")
    return value


class ExtractedExercise(BaseModel):
    """Un esercizio letto da un file del corso, con il testo in semplice+LaTeX."""

    title: ShortText
    statement: ExerciseStatement
    topic: str | None = Field(None, max_length=120)
    difficulty: int = Field(3, ge=1, le=5)
    # Posizione nel documento ("Esercizio 3", "Punto 2"), non il nome del file.
    sourceLabel: str | None = Field(None, max_length=300)

    _clean = field_validator("title", "statement", "topic", "sourceLabel")(_no_control)


class ExtractedExerciseSet(BaseModel):
    """Risultato dell'estrazione: lista vuota se il documento non contiene esercizi."""

    exercises: list[ExtractedExercise] = Field(default=[], max_length=20)


class Citation(BaseModel):
    source_label: str = Field(max_length=500)
    excerpt: str = Field(max_length=2000)

    _clean = field_validator("source_label", "excerpt")(lambda value: value.replace("\x00", ""))


class GuideStep(BaseModel):
    """Un passaggio della risoluzione guidata: obiettivo, aiuto progressivo e passaggio svolto."""

    id: SlugId
    title: ShortText
    goal: GoalText
    hint: HintText
    explanation: ExplanationText
    # Formula chiave già completa di delimitatori LaTeX ($...$ o $$...$$); vuota se il passaggio non ha una formula.
    formula: str = Field("", max_length=2000)
    result: ExplanationText
    commonMistake: str | None = Field(None, max_length=2000)

    _clean = field_validator("title", "goal", "hint", "explanation", "formula", "result", "commonMistake")(_no_control)


class ExerciseGuide(BaseModel):
    """Risoluzione guidata di un esercizio complesso (ai_jobs.result per kind=exercise_guide)."""

    title: ShortText
    # Strategia generale, visibile prima dei passaggi.
    approach: ExplanationText
    prerequisites: list[Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=200)]] = Field(
        default=[], max_length=8
    )
    steps: list[GuideStep] = Field(min_length=2, max_length=12)
    answer: AnswerText
    # Cosa manca negli appunti/materiali; la guida resta comunque svolgibile con metodi standard.
    missingContext: list[Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=300)]] = Field(
        default=[], max_length=8
    )
    # Aggiunte dal worker con i passaggi RAG usati; il modello non le scrive.
    citations: list[Citation] = Field(default=[], max_length=10)

    _clean = field_validator("title", "approach", "answer")(_no_control)

    @field_validator("prerequisites", "missingContext")
    @classmethod
    def _clean_lists(cls, value):
        # JSONB rifiuta NUL: un backup costruito ad arte non deve far fallire l'import con un 500.
        return [item.replace("\x00", "") for item in value]

    @model_validator(mode="after")
    def _unique_step_ids(self):
        _check_unique_ids(self.steps)
        return self


# ---------- reel ----------
# Scene dichiarative disegnate da static/reels.js: il modello non scrive codice, solo cosa mostrare e dove.

ReelColor = Literal["primary", "secondary", "accent", "success", "warning", "error", "neutral"]
# Coordinate in percentuale dell'area di disegno (0 = sinistra/alto, 100 = destra/basso), centro dell'elemento.
Coord = Annotated[float, Field(ge=0, le=100)]


class ReelText(BaseModel):
    type: Literal["text"]
    text: NonEmpty
    x: Coord = 50
    y: Coord = 50
    size: Literal["s", "m", "l"] = "m"
    color: ReelColor = "neutral"


class ReelBox(BaseModel):
    type: Literal["box"]
    id: NonEmpty
    label: NonEmpty
    x: Coord
    y: Coord
    color: ReelColor = "primary"


class ReelArrow(BaseModel):
    # Tra due box della stessa scena; un id inesistente viene ignorato dal disegno.
    type: Literal["arrow"]
    start: NonEmpty
    end: NonEmpty
    label: str = ""


class ReelBar(BaseModel):
    label: NonEmpty
    value: float = Field(ge=0)


class ReelBars(BaseModel):
    type: Literal["bars"]
    items: list[ReelBar] = Field(min_length=1, max_length=6)
    color: ReelColor = "accent"


ReelElement = Annotated[ReelText | ReelBox | ReelArrow | ReelBars, Field(discriminator="type")]


class ReelScene(BaseModel):
    caption: NonEmpty
    elements: list[ReelElement] = Field(min_length=1, max_length=10)
    seconds: int = Field(5, ge=3, le=10)


class Reel(BaseModel):
    title: NonEmpty
    scenes: list[ReelScene] = Field(min_length=1, max_length=6)


class ReelSet(BaseModel):
    reels: list[Reel] = Field(min_length=1, max_length=8)
