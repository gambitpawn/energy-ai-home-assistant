import asyncio
import traceback
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from html import escape
from zoneinfo import ZoneInfo

from fastapi import FastAPI, HTTPException, Query
from fastapi.openapi.docs import get_swagger_ui_html
from fastapi.responses import HTMLResponse

from .collector import Collector
from .component_registry import registry_status
from .config import load_config
from .db import get_prices, init_db, insert_llm, insert_pv_forecast, latest_pv_forecast, latest_rows, price_day_coverage, upsert_prices
from .diagnostics_store import checkpoint_control_run, new_control_run_id, set_current_control_run, start_control_run
from .flexible_loads import discover_flexible_load_entities, ev_state, sauna_state
from .forecast import PVForecaster
from .llm import LLMExplainer
from .load_evaluation import evaluate_matured_load_forecasts, evaluation_report as load_evaluation_report, insert_load_forecast, latest_load_forecast
from .load_forecast import LoadForecaster
from .models import ExplainRequest, ExplainResponse
from .optimizer import build_plan
from .optimizer_store import insert_plan, latest_plan, plan_history
from .pv_evaluation import evaluate_matured_forecasts, evaluation_report
from .training_routes import router as training_router

cfg=load_config(); RUNTIME_VERSION=str(cfg.get("runtime_build") or "unknown")
collector=Collector(cfg); explainer=LLMExplainer(cfg); pv_forecaster=PVForecaster(cfg,collector.ha); load_forecaster=LoadForecaster(cfg)
collector_task=None; maintenance_task=None; price_retry_task=None; PRICE_AREA="SE4"; PRICE_TZ=ZoneInfo("Europe/Stockholm")
PRICE_RETRY_START_HOUR=13; PRICE_RETRY_SECONDS=600.0
_PRICE_REFRESH_LOCK=asyncio.Lock()
_PRICE_REFRESH_STATE={"policy":"coverage_gated_daily_retry_v1","retry_start_local":"13:00","retry_interval_seconds":PRICE_RETRY_SECONDS,"running":False,"attempt_count":0,"last_started_at":None,"last_completed_at":None,"last_result":None,"last_error":None,"next_retry_at":None}

def _price_status(): return {**_PRICE_REFRESH_STATE,"last_result":None if _PRICE_REFRESH_STATE.get("last_result") is None else dict(_PRICE_REFRESH_STATE["last_result"])}

async def _coverage(day): return await asyncio.to_thread(price_day_coverage,PRICE_AREA,day.isoformat(),str(PRICE_TZ))

async def _refresh_price_horizon(days=None):
    now=datetime.now(PRICE_TZ); targets=sorted(set(days or [now.date(),now.date()+timedelta(days=1)])); fetched_at=datetime.now(timezone.utc).isoformat()
    async with _PRICE_REFRESH_LOCK:
        _PRICE_REFRESH_STATE.update({"running":True,"attempt_count":int(_PRICE_REFRESH_STATE.get("attempt_count") or 0)+1,"last_started_at":fetched_at,"last_error":None,"next_retry_at":None})
        result={"area":PRICE_AREA,"dates":{},"total_intervals":0,"complete":False}
        try:
            for day in targets:
                key=day.isoformat()
                try:
                    rows=await collector.ha.nordpool_prices_15m(key,PRICE_AREA,"SEK")
                    if not rows: raise RuntimeError("nordpool_returned_no_price_intervals")
                    await asyncio.to_thread(upsert_prices,PRICE_AREA,rows,fetched_at)
                    coverage=await _coverage(day)
                    ok=bool(coverage.get("complete"))
                    result["dates"][key]={"ok":ok,"fetched_intervals":len(rows),"coverage":coverage,"error":None if ok else "price_day_incomplete"}
                    result["total_intervals"]+=len(rows)
                except Exception as exc:
                    try: coverage=await _coverage(day)
                    except Exception as coverage_exc: coverage={"complete":False,"error":repr(coverage_exc)}
                    result["dates"][key]={"ok":bool(coverage.get("complete")),"fetched_intervals":0,"coverage":coverage,"error":repr(exc)}
            result["complete"]=bool(result["dates"]) and all(item.get("ok") for item in result["dates"].values())
            _PRICE_REFRESH_STATE.update({"last_completed_at":datetime.now(timezone.utc).isoformat(),"last_result":result,"last_error":None if result["complete"] else "one_or_more_price_days_incomplete"})
            return result
        except Exception as exc:
            _PRICE_REFRESH_STATE["last_error"]=repr(exc); raise
        finally:
            _PRICE_REFRESH_STATE["running"]=False

def _seconds_until_price_window(now=None):
    local=(now or datetime.now(PRICE_TZ)).astimezone(PRICE_TZ); target=datetime(local.year,local.month,local.day,PRICE_RETRY_START_HOUR,tzinfo=PRICE_TZ)
    if target <= local:
        next_day=local.date()+timedelta(days=1); target=datetime(next_day.year,next_day.month,next_day.day,PRICE_RETRY_START_HOUR,tzinfo=PRICE_TZ)
    return max(1.0,(target-local).total_seconds())

def _price_retry_backoff_remaining(now=None):
    raw=_PRICE_REFRESH_STATE.get("last_completed_at") or _PRICE_REFRESH_STATE.get("last_started_at")
    if not raw: return 0.0
    try:
        stamp=datetime.fromisoformat(str(raw).replace("Z","+00:00"))
        if stamp.tzinfo is None: stamp=stamp.replace(tzinfo=timezone.utc)
        current=(now or datetime.now(timezone.utc)).astimezone(timezone.utc)
        return max(0.0,PRICE_RETRY_SECONDS-(current-stamp.astimezone(timezone.utc)).total_seconds())
    except Exception: return 0.0

async def _missing_price_targets(now=None):
    local=(now or datetime.now(PRICE_TZ)).astimezone(PRICE_TZ); targets=[]
    today=local.date(); today_coverage=await _coverage(today)
    if not today_coverage.get("complete"): targets.append(today)
    if local.hour >= PRICE_RETRY_START_HOUR:
        tomorrow=today+timedelta(days=1); tomorrow_coverage=await _coverage(tomorrow)
        if not tomorrow_coverage.get("complete"): targets.append(tomorrow)
    return targets

async def _price_retry_loop():
    while True:
        try:
            now=datetime.now(PRICE_TZ); targets=await _missing_price_targets(now)
            if targets:
                remaining=_price_retry_backoff_remaining()
                if remaining > 0:
                    _PRICE_REFRESH_STATE["next_retry_at"]=(datetime.now(timezone.utc)+timedelta(seconds=remaining)).isoformat()
                    await asyncio.sleep(remaining)
                    continue
                result=await _refresh_price_horizon(targets)
                delay=1.0 if result.get("complete") else PRICE_RETRY_SECONDS
            else: delay=_seconds_until_price_window(now)
            _PRICE_REFRESH_STATE["next_retry_at"]=(datetime.now(timezone.utc)+timedelta(seconds=delay)).isoformat()
            await asyncio.sleep(delay)
        except asyncio.CancelledError: raise
        except Exception as exc:
            _PRICE_REFRESH_STATE.update({"last_error":repr(exc),"next_retry_at":(datetime.now(timezone.utc)+timedelta(seconds=PRICE_RETRY_SECONDS)).isoformat()})
            await asyncio.sleep(PRICE_RETRY_SECONDS)

async def _refresh_pv_forecast():
    forecast=await pv_forecaster.refresh(); insert_pv_forecast(forecast)
    return {"ok":True,"generated_at":forecast["generated_at"],"intervals":len(forecast["rows"]),"interval_minutes":forecast["interval_minutes"],"horizon_hours":forecast["horizon_hours"],"model":forecast["model"]}

async def _refresh_load_forecast():
    forecast=await asyncio.to_thread(load_forecaster.refresh); inserted=await asyncio.to_thread(insert_load_forecast,forecast)
    return {"ok":True,"generated_at":forecast["generated_at"],"intervals":inserted,"interval_minutes":forecast["interval_minutes"],"horizon_hours":forecast["horizon_hours"],"model":forecast["model"],"composition":forecast.get("composition"),"energy_kwh":forecast.get("energy_kwh")}

async def _refresh_optimizer_plan():
    plan=await asyncio.to_thread(build_plan,cfg); inserted=await asyncio.to_thread(insert_plan,plan)
    return {"ok":True,"generated_at":plan["generated_at"],"planner":plan["planner"],"mode":plan["mode"],"intervals":inserted,"horizon_hours":plan["horizon_hours"],"initial_soc_pct":plan["initial_soc_pct"],"summary":plan["summary"]}

def _seconds_to_next_quarter():
    now=datetime.now(timezone.utc); next_minute=((now.minute//15)+1)*15; target=now.replace(minute=0,second=20,microsecond=0)+timedelta(hours=1) if next_minute>=60 else now.replace(minute=next_minute,second=20,microsecond=0); return max(5.0,(target-now).total_seconds())

async def _forecast_maintenance_loop():
    while True:
        await asyncio.sleep(_seconds_to_next_quarter())
        run_id = new_control_run_id()
        set_current_control_run(run_id)
        await asyncio.to_thread(
            start_control_run,
            run_id,
            trigger="scheduled_quarter",
            payload={"scheduled_offset_seconds": 20},
        )
        fatal_error = None
        try:
            for stage, fn, args in (
                ("pv_forecast_evaluation", evaluate_matured_forecasts, (7,)),
                ("load_forecast_evaluation", evaluate_matured_load_forecasts, (7,)),
            ):
                try:
                    await asyncio.to_thread(fn, *args)
                    await asyncio.to_thread(checkpoint_control_run, run_id, stage=stage, status="completed")
                except Exception as exc:
                    await asyncio.to_thread(
                        checkpoint_control_run,
                        run_id,
                        stage=stage,
                        status="failed_nonfatal",
                        error=repr(exc),
                        payload={"traceback": traceback.format_exc(limit=40)},
                    )
            try:
                pv = await _refresh_pv_forecast()
                await asyncio.to_thread(
                    checkpoint_control_run,
                    run_id,
                    stage="pv_forecast",
                    status="completed",
                    payload={"generated_at": pv.get("generated_at"), "model": pv.get("model")},
                )
            except Exception as exc:
                await asyncio.to_thread(
                    checkpoint_control_run,
                    run_id,
                    stage="pv_forecast",
                    status="failed_nonfatal",
                    error=repr(exc),
                    payload={"traceback": traceback.format_exc(limit=40)},
                )
            try:
                load = await _refresh_load_forecast()
                await asyncio.to_thread(
                    checkpoint_control_run,
                    run_id,
                    stage="load_forecast",
                    status="completed",
                    payload={"generated_at": load.get("generated_at"), "model": load.get("model")},
                )
            except Exception as exc:
                await asyncio.to_thread(
                    checkpoint_control_run,
                    run_id,
                    stage="load_forecast",
                    status="failed_nonfatal",
                    error=repr(exc),
                    payload={"traceback": traceback.format_exc(limit=40)},
                )
            try:
                result = await _refresh_optimizer_plan()
                actuator_status = str((result.get("actuator") or {}).get("status") or "unknown")
                selector_status = str((result.get("model_selector") or {}).get("status") or "ok")
                final_status = (
                    "degraded"
                    if actuator_status in {"failed", "no_control_candidate"}
                    or selector_status in {"failed", "no_information_vintage"}
                    else "completed"
                )
                await asyncio.to_thread(
                    checkpoint_control_run,
                    run_id,
                    stage="quarter_complete",
                    status=final_status,
                    payload={
                        "optimizer_generated_at": result.get("generated_at"),
                        "actuator_status": actuator_status,
                        "selector_status": selector_status,
                    },
                    completed=True,
                )
            except Exception as exc:
                fatal_error = repr(exc)
                await asyncio.to_thread(
                    checkpoint_control_run,
                    run_id,
                    stage="optimizer_pipeline",
                    status="failed",
                    error=fatal_error,
                    payload={"traceback": traceback.format_exc(limit=40)},
                    completed=True,
                )
        finally:
            set_current_control_run(None)

@asynccontextmanager
async def lifespan(app):
    global collector_task,maintenance_task,price_retry_task
    print("energy-ai startup: initializing SQLite schema", flush=True)
    init_db()
    print("energy-ai startup: collecting initial HA state", flush=True)
    # Historical bucket repair runs in a bounded maintenance worker after startup.
    try: await collector.run_once()
    except Exception as exc: collector.last_error=repr(exc)
    for coro in (_refresh_price_horizon,_refresh_pv_forecast,_refresh_load_forecast,_refresh_optimizer_plan):
        print(f"energy-ai startup: {coro.__name__}", flush=True)
        try: await coro()
        except Exception as exc: print(f"energy-ai startup: {coro.__name__} failed ({type(exc).__name__})", flush=True)
    for fn in (evaluate_matured_forecasts,evaluate_matured_load_forecasts):
        print(f"energy-ai startup: {fn.__name__}", flush=True)
        try: await asyncio.to_thread(fn,7)
        except Exception as exc: print(f"energy-ai startup: {fn.__name__} failed ({type(exc).__name__})", flush=True)
    print("energy-ai startup: core initialization complete", flush=True)
    collector_task=asyncio.create_task(collector.loop()); maintenance_task=asyncio.create_task(_forecast_maintenance_loop()); price_retry_task=asyncio.create_task(_price_retry_loop(),name="energy-ai-price-retry"); yield; collector.stop()
    tasks=[task for task in (collector_task,maintenance_task,price_retry_task) if task]
    for task in tasks:
        if task: task.cancel()
    if tasks: await asyncio.gather(*tasks,return_exceptions=True)
    await collector.close()

app=FastAPI(title="Energy AI",version=RUNTIME_VERSION,description="Read-only HA energy data, component-based forecasts, deterministic shadow planning, continuous evaluation and LLM analysis",lifespan=lifespan,docs_url=None,redoc_url=None)
app.include_router(training_router)

POWER_CATEGORIES={"pv_power","house_load","grid_power","battery_power"}
KEYWORDS={"pv_power":["pv","solar","solinteg","photovoltaic","yield","inverter"],"house_load":["load","house","home","consumption","förbrukning","load power"],"grid_power":["grid","meter","import","export","nät","feed in","feed-in"],"battery_power":["battery","batteri","charge","discharge","bat power"],"battery_soc":["battery","batteri","soc","state of charge"],"spot_price":["spot","price","elpris","nordpool","electricity price","tibber"]}

def _row(entity,score=0):
    attrs=entity.get("attributes",{}) or {}; return {"entity_id":entity.get("entity_id"),"friendly_name":attrs.get("friendly_name"),"state":entity.get("state"),"unit":attrs.get("unit_of_measurement"),"device_class":attrs.get("device_class"),"score":score}

def _candidate_score(entity,category):
    entity_id=str(entity.get("entity_id","")).lower(); attrs=entity.get("attributes",{}) or {}; name=str(attrs.get("friendly_name","")).lower(); unit=str(attrs.get("unit_of_measurement","")).lower(); device_class=str(attrs.get("device_class","")).lower(); text=f"{entity_id} {name}"; score=sum(5 for kw in KEYWORDS[category] if kw in text)
    if category in POWER_CATEGORIES:
        if device_class=="power": score+=5
        if unit in {"w","kw"}: score+=4
    elif category=="battery_soc":
        if device_class=="battery": score+=5
        if unit=="%": score+=3
    elif category=="spot_price" and any(x in unit for x in ["kwh","mwh","sek","kr","öre","eur"]): score+=4
    if entity.get("state") in (None,"unknown","unavailable",""): score-=3
    return score

def _discover_candidates(states):
    result={}
    for category in ["pv_power","house_load","grid_power","battery_power","battery_soc","spot_price"]:
        ranked=[]
        for entity in states:
            score=_candidate_score(entity,category)
            if score>=4: ranked.append(_row(entity,score))
        ranked.sort(key=lambda x:(-x["score"],x["entity_id"] or "")); result[category]=ranked[:30]
    return result

def _generic_energy_candidates(states):
    power=[]; percent=[]; price=[]; keyword=[]; words=["solinteg","inverter","battery","batter","grid","meter","solar","pv","power","nordpool","tibber","price","spa","pool","bastu","sauna"]
    for entity in states:
        attrs=entity.get("attributes",{}) or {}; unit=str(attrs.get("unit_of_measurement","")).lower(); dc=str(attrs.get("device_class","")).lower(); text=f"{entity.get('entity_id','')} {attrs.get('friendly_name','')}".lower(); row=_row(entity)
        if dc=="power" or unit in {"w","kw"}: power.append(row)
        if unit=="%" or dc=="battery": percent.append(row)
        if any(x in unit for x in ["kwh","mwh","sek","kr","öre","eur"]) and any(x in text for x in ["price","spot","nordpool","tibber","elpris"]): price.append(row)
        if any(w in text for w in words): keyword.append(row)
    key=lambda x:(x["friendly_name"] or x["entity_id"] or "").lower(); return {"all_power_sensors":sorted(power,key=key)[:100],"battery_percent_candidates":sorted(percent,key=key)[:100],"price_candidates":sorted(price,key=key)[:100],"energy_keyword_matches":sorted(keyword,key=key)[:150]}

def _table(rows,show_score=True):
    header="<th>Score</th>" if show_score else ""; body=[]
    for row in rows:
        score=f"<td>{row.get('score','')}</td>" if show_score else ""; body.append("<tr>"+f"<td><code>{escape(str(row.get('entity_id') or ''))}</code></td><td>{escape(str(row.get('friendly_name') or ''))}</td><td>{escape(str(row.get('state') or ''))}</td><td>{escape(str(row.get('unit') or ''))}</td><td>{escape(str(row.get('device_class') or ''))}</td>{score}</tr>")
    if not body: body.append(f"<tr><td colspan='{6 if show_score else 5}'>No candidates</td></tr>")
    return "<table><thead><tr><th>Entity</th><th>Name</th><th>State</th><th>Unit</th><th>Device class</th>"+header+"</tr></thead><tbody>"+"".join(body)+"</tbody></table>"

@app.get("/",response_class=HTMLResponse)
async def root():
    return f'''<!doctype html><html lang="sv"><head><meta charset="utf-8"><title>Energy AI</title></head><body><h1>Energy AI</h1><p>Runtime <code>{RUNTIME_VERSION}</code>. Fysisk styrning är avstängd.</p><ul><li><a href="optimizer/plan">Deterministic shadow plan</a></li><li><a href="optimizer/status">Optimizer status</a></li><li><a href="components">Load component registry</a></li><li><a href="forecast/load">Load forecast</a></li><li><a href="forecast/load/evaluation">Load online evaluation</a></li><li><a href="forecast/pv">PV forecast</a></li><li><a href="forecast/pv/evaluation">PV online evaluation</a></li><li><a href="flexible-loads">EV / sauna state</a></li><li><a href="discover/flexible">Discover flexible loads</a></li><li><a href="training">Training data</a></li><li><a href="prices">15-minute prices</a></li><li><a href="discover">Discover HA entities</a></li><li><a href="health">Health</a></li><li><a href="config">Configuration</a></li><li><a href="docs">API docs</a></li></ul></body></html>'''

@app.get("/docs",include_in_schema=False)
async def custom_docs(): return get_swagger_ui_html(openapi_url="openapi.json",title="Energy AI API docs")
@app.get("/components")
async def components(): return registry_status(cfg)
@app.get("/optimizer/refresh")
async def optimizer_refresh():
    try: return await _refresh_optimizer_plan()
    except Exception as exc: raise HTTPException(500,f"Optimizer plan failed: {exc!r}")
@app.get("/optimizer/plan")
async def optimizer_plan(limit:int=Query(144,ge=1,le=500)):
    result=latest_plan(limit)
    if result.get("generated_at") is None:
        try: await _refresh_optimizer_plan(); result=latest_plan(limit)
        except Exception as exc: raise HTTPException(500,f"Optimizer plan failed: {exc!r}")
    return result
@app.get("/optimizer/status")
async def optimizer_status():
    plan=latest_plan(1)
    return {"runtime_build":RUNTIME_VERSION,"mode":"shadow_read_only","planner":(cfg.get("optimizer") or {}).get("planner"),"configured":cfg.get("optimizer") or {},"latest_plan_generated_at":plan.get("generated_at"),"latest_summary":plan.get("summary"),"physical_writes_enabled":False}
@app.get("/optimizer/history")
async def optimizer_history(limit:int=Query(20,ge=1,le=100)): return {"plans":plan_history(limit)}
@app.get("/forecast/pv/refresh")
async def forecast_pv_refresh(): return await _refresh_pv_forecast()
@app.get("/forecast/pv")
async def forecast_pv(limit:int=Query(144,ge=1,le=500)): return {"unit":"kW","interval_minutes":15,**latest_pv_forecast(limit)}
@app.get("/forecast/pv/evaluation")
async def forecast_pv_evaluation(days:int=Query(30,ge=1,le=180)): return await asyncio.to_thread(evaluation_report,days)
@app.post("/forecast/pv/evaluate-now")
async def forecast_pv_evaluate_now(): return await asyncio.to_thread(evaluate_matured_forecasts,30)
@app.get("/forecast/load/refresh")
async def forecast_load_refresh(): return await _refresh_load_forecast()
@app.get("/forecast/load")
async def forecast_load(limit:int=Query(144,ge=1,le=500)):
    result=latest_load_forecast(limit)
    if result.get("generated_at") is None: await _refresh_load_forecast(); result=latest_load_forecast(limit)
    return {"unit":"kW","interval_minutes":15,**result}
@app.get("/forecast/load/evaluation")
async def forecast_load_evaluation(days:int=Query(30,ge=1,le=180)): return await asyncio.to_thread(load_evaluation_report,days)
@app.post("/forecast/load/evaluate-now")
async def forecast_load_evaluate_now(): return await asyncio.to_thread(evaluate_matured_load_forecasts,30)
@app.get("/flexible-loads")
async def flexible_loads_state(): return {"ev":ev_state(cfg),"sauna":sauna_state(cfg),"registry":registry_status(cfg),"read_only":True}
@app.get("/discover/flexible")
async def discover_flexible():
    ranked=await discover_flexible_load_entities(collector.ha); return {"configured":cfg.get("entities") or {},"registry":registry_status(cfg),"ranked":ranked}
@app.get("/prices/refresh")
async def prices_refresh(): return await _refresh_price_horizon()
@app.get("/prices")
async def prices(limit:int=Query(192,ge=1,le=500)): return {"area":PRICE_AREA,"unit":"öre/kWh","interval_minutes":15,"refresh":_price_status(),"prices":get_prices(PRICE_AREA,limit)}
@app.get("/prices/status")
async def prices_status(): return _price_status()
@app.get("/ha-diagnostics")
async def ha_diagnostics(): return await collector.ha.diagnostics()
@app.get("/discover",response_class=HTMLResponse)
async def discover():
    states=await collector.ha.all_states(); groups=_discover_candidates(states); generic=_generic_energy_candidates(states); labels={"pv_power":"PV power","house_load":"House load","grid_power":"Grid power","battery_power":"Battery power","battery_soc":"Battery SOC","spot_price":"Spot price"}; sections=[f"<h2>{labels[k]}</h2>{_table(v)}" for k,v in groups.items()]; sections += ["<h2>All power sensors</h2>"+_table(generic["all_power_sensors"],False),"<h2>Energy keyword matches</h2>"+_table(generic["energy_keyword_matches"],False)]; return "<html><body><h1>Discover Home Assistant entities</h1>"+"".join(sections)+"</body></html>"
@app.get("/discover.json")
async def discover_json():
    states=await collector.ha.all_states(); return {"ranked":_discover_candidates(states),"generic":_generic_energy_candidates(states)}
@app.get("/health")
async def health():
    plan=latest_plan(1)
    persistence=collector.persistence_status()
    return {"ok":collector.last_error is None and persistence["last_error"] is None,"persistence":persistence,"runtime_build":RUNTIME_VERSION,"read_only":True,"collector_running":collector.running,"forecast_evaluation_running":maintenance_task is not None and not maintenance_task.done(),"price_retry_running":price_retry_task is not None and not price_retry_task.done(),"price_refresh":_price_status(),"ha_api_authenticated":collector.ha.authenticated,"last_error":collector.last_error,"component_count":len(registry_status(cfg)["active_ids"]),"optimizer_mode":"shadow_read_only","optimizer_latest_plan":plan.get("generated_at"),"openai_configured":explainer.client is not None,"llm_model":explainer.model}
@app.get("/config")
async def config(): return cfg
@app.get("/state")
async def state(): return collector.latest
@app.post("/collect-now")
async def collect_now(): return await collector.run_once()
@app.get("/history")
async def history(resolution:str=Query("15m",pattern="^(raw|15m)$"),limit:int=Query(96,ge=1,le=1000)): return latest_rows("raw_state" if resolution=="raw" else "state_15m",limit)
@app.post("/explain",response_model=ExplainResponse)
async def explain(req:ExplainRequest):
    payload={"proposed_action":req.proposed_action,"reason_data":req.reason_data,"policy":cfg.get("policy",{})}
    if req.include_current_state and collector.latest is not None: payload["current_state"]=collector.latest.model_dump()
    text=await asyncio.to_thread(explainer.explain,payload); now=datetime.now(timezone.utc).isoformat(); insert_llm(now,explainer.model,payload,text); return ExplainResponse(explanation_sv=text,model=explainer.model)
