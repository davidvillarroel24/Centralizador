import os
from dotenv import load_dotenv

BASE_DIR = os.path.dirname(os.path.dirname(__file__))
load_dotenv(os.path.join(BASE_DIR, ".env"))

DATA_DIR = os.path.join(BASE_DIR, "data", "raw")
CONFIG_DIR = os.path.join(BASE_DIR, "gatfh")

ML_DIR = os.path.join(BASE_DIR, "data", "ml")
CSV_DATASET_ACUMULACION = os.path.join(ML_DIR, "dataset_riesgo_acumulacion.csv")
CSV_DATASET_INACTIVIDAD = os.path.join(ML_DIR, "dataset_riesgo_inactividad.csv")

MODELO_ACUMULACION = os.path.join(ML_DIR, "modelo_acumulacion.joblib")
MODELO_INACTIVIDAD = os.path.join(ML_DIR, "modelo_inactividad.joblib")

os.makedirs(DATA_DIR, exist_ok=True)
os.makedirs(ML_DIR, exist_ok=True)

CSV_CURSOS = os.path.join(DATA_DIR, "cursos.csv")
CSV_DETALLES = os.path.join(DATA_DIR, "detalles.csv")
CSV_PROFESORES = os.path.join(DATA_DIR, "profesores.csv")
CSV_CALIFICACIONES = os.path.join(DATA_DIR, "calificaciones.csv")
CSV_TAREAS = os.path.join(DATA_DIR, "tareas.csv")
CSV_UNIDADES = os.path.join(DATA_DIR, "unidades.csv")
CSV_ARCHIVOS_DETALLES = os.path.join(DATA_DIR, "archivos_detalles.csv")
CSV_ARCHIVOS_CALIFICACIONES = os.path.join(DATA_DIR, "archivos_calificaciones.csv")
CSV_TAREAS_DOCENTES = os.path.join(DATA_DIR, "tareas_docente.csv")
CSV_ESTUDIANTES = os.path.join(DATA_DIR, "estudiantes.csv")

JSON_CURSOS = os.path.join(DATA_DIR, "cursos.json")
JSON_TAREAS = os.path.join(DATA_DIR, "tareas.json")
JSON_DETALLES= os.path.join(DATA_DIR, "detalle.json")
JSON_CALIFICACION= os.path.join(DATA_DIR, "calificacion.json")
JSON_PROFESORES= os.path.join(DATA_DIR, "profesores.json")
JSON_ESTUDIANTES= os.path.join(DATA_DIR, "estudiantes.json")
JSON_PARTICIPANTES= os.path.join(DATA_DIR, "participantes.json")
JSON_MATERIALES= os.path.join(DATA_DIR, "materiales.json")
JSON_ASIGNACION= os.path.join(DATA_DIR, "asignacion.json")
JSON_NOTAS_EST= os.path.join(DATA_DIR, "notas_est.json")
JSON_CATEGORIAS= os.path.join(DATA_DIR, "categorias.json")
JSON_CARRERAS= os.path.join(DATA_DIR, "carreras.json")
JSON_LINKCARRERAS= os.path.join(DATA_DIR, "linkcarreras.json")

JSON_AJAX= os.path.join(CONFIG_DIR, "sesskey.json")
JSON_CONFIG_TAREAS=os.path.join(CONFIG_DIR, "config_tareas.json")

DB_PATH = os.path.join(DATA_DIR, "moodle_relacional.db")

BASE_URL = os.environ.get("MOODLE_BASE_URL", "https://tecbamoodle.com")

COOKIES = {
    "MoodleSession": os.environ.get("MOODLE_SESSION_COOKIE", "")
}
