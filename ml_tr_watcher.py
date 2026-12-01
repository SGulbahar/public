"""
 ML Transaction Count Anomali Watcher
 ====================================
 Harici modelin urettigi tr_anomaly_result.json dosyasini periyodik okur,
 yeni alarm varsa anomaly_events tablosuna 'ml_tr' tipinde ekler ve
 engine'e RCA/Zabbix/Cascade tetikleme istegi gonderir.

 ml_p95_watcher.py ile ayni yapi; farklar:
  - Islem sayisi hem beklenenin USTUNDE hem ALTINDA anomali olabilir (anomaly_direction).
    Altinda olmasi (trafik dususu) genelde daha kritiktir: kesinti veya erisim sorunu isareti.
  - Tekrar kontrolu summary icinde gecen pencere etiketiyle yapilir ("[pencere 10:00]").

 Dosya: ML_TR_RESULT_PATH (varsayilan /app/ML_Inference/anomalies/tr_anomaly_result.json)
"""
import asyncio
import json
import logging
import os
from datetime import datetime, timedelta
from typing import Optional

import httpx
from sqlalchemy import select

from app.database import AsyncSessionLocal, AnomalyEvent
from app.settings import settings

logger = logging.getLogger(__name__)

# ── Konfigurasyon ─────────────────────────────────────────
ML_RESULT_PATH = os.environ.get(
    "ML_TR_RESULT_PATH",
    "/app/ML_Inference/anomalies/tr_anomaly_result.json"
)
POLL_SECONDS = int(os.environ.get("ML_TR_POLL_SECONDS", "60"))
ENGINE_URL = os.environ.get("ENGINE_URL", getattr(settings, "engine_url", "http://engine:8001"))

STATUS_MAP = {"CRITICAL": "DISASTER", "WARNING": "WARNING"}
YON_METNI = {
    "above_expected": "beklenenin ÜSTÜNDE",
    "below_expected": "beklenenin ALTINDA",
}

_son_run_at: Optional[str] = None
_watcher_aktif = False
_watcher_task: Optional[asyncio.Task] = None


def watcher_durum() -> dict:
    return {
        "aktif": _watcher_aktif,
        "son_run_at": _son_run_at,
        "dosya_yolu": ML_RESULT_PATH,
        "dosya_var": os.path.exists(ML_RESULT_PATH),
        "poll_seconds": POLL_SECONDS,
    }


def _dosya_oku() -> Optional[dict]:
    if not os.path.exists(ML_RESULT_PATH):
        return None
    try:
        with open(ML_RESULT_PATH, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception as e:
        logger.error(f"ML tr dosya okuma hatasi: {e}")
        return None


def _sayi(v) -> str:
    """11642 -> '11.642'"""
    return f"{int(round(v)):,}".replace(",", ".")


def _pencere_etiketi(window: Optional[str]) -> str:
    """'2026-12-01T10:00:00' -> '2026-12-01 10:00' (tekrar kontrolu icin summary'de gecer)."""
    if not window:
        return ""
    try:
        return datetime.fromisoformat(str(window)).strftime("%Y-%m-%d %H:%M")
    except ValueError:
        return str(window)


def _anomali_donustur(alarm: dict) -> dict:
    """ML transaction alarm kaydini Lumen anomali formatina cevirir."""
    status = alarm.get("anomaly_status", "WARNING")
    severity = STATUS_MAP.get(status, "WARNING")

    service = alarm.get("servicename", "UNKNOWN")
    channel = str(alarm.get("channel", "unknown"))
    channel_name = alarm.get("channelname", channel)

    actual = float(alarm.get("transaction_count", 0) or 0)
    predicted = float(alarm.get("predicted_transaction_count", 0) or 0)
    residual = float(alarm.get("residual", actual - predicted) or 0)
    rel = float(alarm.get("relative_absolute_residual", 0) or 0)
    yon = alarm.get("anomaly_direction") or ("above_expected" if residual >= 0 else "below_expected")
    pencere = _pencere_etiketi(alarm.get("window_15m"))

    isaret = "+" if residual >= 0 else "-"
    summary = (
        f"{service} [{channel_name}] - ML Islem Sayisi Anomalisi: "
        f"Gercek {_sayi(actual)}, Beklenen {_sayi(predicted)} "
        f"(Fark: {isaret}{_sayi(abs(residual))}, {isaret}%{rel * 100:.0f}, {YON_METNI.get(yon, yon)})"
        f"{f' [pencere {pencere}]' if pencere else ''}"
    )

    return {
        "service": service,
        "channel_code": channel,
        "anomaly_type": "ml_tr",
        "severity": severity,
        "summary": summary,
        "error_rate": None,          # bu model hata orani uretmiyor
        "elapsed_mean": None,        # bu model yanit suresi uretmiyor
        "tx_count": int(actual),
        "score": rel,
        "window_15m": alarm.get("window_15m"),
        "pencere": pencere,
        "direction": yon,
        "predicted_tx": predicted,
    }


async def _zaten_var_mi(anomali: dict) -> bool:
    """Ayni servis/kanal/pencere icin kayit var mi (restart sonrasi ayni dosyanin tekrar islenmesine karsi)."""
    async with AsyncSessionLocal() as session:
        stmt = (
            select(AnomalyEvent.id)
            .where(AnomalyEvent.service == anomali["service"])
            .where(AnomalyEvent.channel_code == anomali["channel_code"])
            .where(AnomalyEvent.anomaly_type == "ml_tr")
            .where(AnomalyEvent.detected_at >= datetime.utcnow() - timedelta(hours=2))
        )
        if anomali.get("pencere"):
            stmt = stmt.where(AnomalyEvent.summary.like(f"%[pencere {anomali['pencere']}]%"))
        else:
            stmt = stmt.where(AnomalyEvent.detected_at >= datetime.utcnow() - timedelta(minutes=20))
        result = await session.execute(stmt)
        return result.first() is not None


async def _anomali_kaydet(anomali: dict) -> Optional[int]:
    try:
        if await _zaten_var_mi(anomali):
            return None
        async with AsyncSessionLocal() as session:
            kayit = AnomalyEvent(
                detected_at=datetime.utcnow(),
                anomaly_type=anomali["anomaly_type"],
                channel_code=anomali["channel_code"],
                service=anomali["service"],
                severity=anomali["severity"],
                summary=anomali["summary"],
                error_rate=anomali["error_rate"],
                elapsed_mean=anomali["elapsed_mean"],
                tx_count=anomali["tx_count"],
                score=anomali["score"],
            )
            session.add(kayit)
            await session.commit()
            await session.refresh(kayit)
            return kayit.id
    except Exception as e:
        logger.error(f"ML tr anomali kaydetme hatasi: {e}")
        return None


async def _engine_tetikle(anomali: dict, anomali_id: int):
    try:
        payload = {k: v for k, v in anomali.items() if k not in ("window_15m", "pencere")}
        payload["id"] = anomali_id
        async with httpx.AsyncClient(timeout=15) as client:
            await client.post(f"{ENGINE_URL}/rca-trigger", json=payload)
    except Exception as e:
        logger.error(f"Engine rca-trigger istegi basarisiz (ml_tr): {e}")


async def _watcher_loop():
    global _son_run_at, _watcher_aktif
    _watcher_aktif = True
    logger.info(f"ML TR watcher baslatildi: {ML_RESULT_PATH} ({POLL_SECONDS}sn)")

    while True:
        try:
            data = await asyncio.get_event_loop().run_in_executor(None, _dosya_oku)
            if data:
                run_at = data.get("run_at")
                if run_at and run_at != _son_run_at:
                    _son_run_at = run_at
                    alarms = data.get("alarms", [])
                    if alarms:
                        logger.info(f"ML TR: yeni calisma {run_at}, {len(alarms)} alarm")
                    for alarm in alarms:
                        anomali = _anomali_donustur(alarm)
                        anomali_id = await _anomali_kaydet(anomali)
                        if anomali_id:
                            logger.info(
                                f"ML TR anomali eklendi: id={anomali_id} "
                                f"{anomali['service']}[{anomali['channel_code']}] "
                                f"{anomali['severity']} {anomali['direction']}"
                            )
                            asyncio.create_task(_engine_tetikle(anomali, anomali_id))
        except Exception as e:
            logger.error(f"ML TR watcher loop hatasi: {e}")

        await asyncio.sleep(POLL_SECONDS)


def watcher_baslat() -> asyncio.Task:
    global _watcher_task
    _watcher_task = asyncio.create_task(_watcher_loop())
    return _watcher_task


async def watcher_durdur():
    global _watcher_task, _watcher_aktif
    _watcher_aktif = False
    if _watcher_task:
        _watcher_task.cancel()
        try:
            await _watcher_task
        except asyncio.CancelledError:
            pass
