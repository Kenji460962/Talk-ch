"""The single-player flight page. Flight state stays in the browser."""
from fastapi import APIRouter, Request
from fastapi.templating import Jinja2Templates

router = APIRouter()
templates = Jinja2Templates(directory="templates")


@router.get("/flight-simulator", include_in_schema=False)
async def flight_simulator_page(request: Request):
    return templates.TemplateResponse(request, "flight_simulator.html")
