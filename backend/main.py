from fastapi import FastAPI
from services.assessment.app.main import app as assessment_app
from services.matching.app.main import app as matching_app
from services.registry.app.main import app as registry_app
from services.scheduling.app.main import app as scheduling_app

app = FastAPI(title="KakiMETch API Gateway")

app.mount("/assessment", assessment_app)
app.mount("/matching", matching_app)
app.mount("/registry", registry_app)
app.mount("/scheduling", scheduling_app)
