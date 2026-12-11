"""Composition root for the Trubot process."""

from __future__ import annotations

import logging
import tempfile
from dataclasses import replace
from datetime import timedelta
from pathlib import Path
from uuid import uuid4

import discord
from dotenv import load_dotenv
from openai import AsyncOpenAI

from trubot.attention import AttentionTracker
from trubot.aurora_image import AuroraImageGenerator
from trubot.budget import BudgetError, UsageLedger
from trubot.config import ConfigurationError, Settings
from trubot.context_tools import ContextTools
from trubot.discord_client import TruBotClient
from trubot.distillation import GraphDistiller
from trubot.health import ReadinessFile
from trubot.ingestion import MessageIngestor
from trubot.learning import LearningStore, LearningUnavailable
from trubot.openai_responder import OpenAITruaxResponder
from trubot.outdoors import OutdoorFeature, OutdoorStore
from trubot.participation import ParticipationPolicy, ParticipationTracker
from trubot.photos import PhotoMemory
from trubot.requested_scenes import RequestedScenes, SceneStore
from trubot.up_conditions import UPConditionsSkill
from trubot.up_night import UPNightLocationSkill, UPNightSkill

logger = logging.getLogger(__name__)


def build_client(settings: Settings, *, spending_purpose: str = "runtime") -> TruBotClient:
    # A maintenance client may close without ever starting a gateway. Its cleanup
    # must never unlink the live process's heartbeat or another study's marker.
    # Isolate before construction, including callers that use production Settings.
    if spending_purpose == "maintenance":
        settings = replace(
            settings,
            ready_file=Path(tempfile.gettempdir()) / f"trubot-maintenance-{uuid4().hex}.ready",
        )
    intents = discord.Intents.none()
    intents.guilds = True
    intents.guild_messages = True
    intents.guild_reactions = True
    intents.message_content = True

    budget = UsageLedger(settings.usage_ledger_path)
    budget.check()
    openai_client = AsyncOpenAI(
        api_key=settings.openai_api_key,
        timeout=settings.openai_timeout_seconds,
        max_retries=0,
        base_url="https://api.openai.com/v1",
    )
    responder = OpenAITruaxResponder(
        openai_client,
        model=settings.openai_model,
        max_output_tokens=settings.openai_max_output_tokens,
        budget=budget,
        max_retries=settings.openai_max_retries,
        purpose=spending_purpose,
        context_tools=ContextTools((UPConditionsSkill(), UPNightSkill(), UPNightLocationSkill())),
    )
    participation = ParticipationTracker(
        ParticipationPolicy(
            delay=timedelta(seconds=settings.auto_delay_seconds),
            activity_window=timedelta(seconds=settings.auto_activity_window_seconds),
            min_interval=timedelta(seconds=settings.auto_min_interval_seconds),
            daily_limit=settings.auto_daily_limit,
            min_participants=settings.auto_min_participants,
        )
    )
    attention = AttentionTracker(timedelta(seconds=settings.followup_window_seconds))
    readiness = ReadinessFile(
        settings.ready_file,
        refresh_seconds=settings.health_refresh_seconds,
    )
    learning = None
    try:
        learning = MessageIngestor(
            LearningStore(
                settings.learning_store_path, retention_days=settings.learning_retention_days
            ),
            settings.allowed_channel_ids,
            batch_size=settings.learning_batch_size,
        )
    except LearningUnavailable:
        logger.warning("Learning paused: verified private state unavailable")
    photos = PhotoMemory(learning, responder) if learning else None
    scene_store = SceneStore(settings.learning_store_path.with_name("requested-scenes.sqlite3"))
    images = AuroraImageGenerator(
        openai_client, budget, store=scene_store, draft=responder.draft_scene
    )
    return TruBotClient(
        settings=settings,
        responder=responder,
        aurora=(
            OutdoorFeature(
                OutdoorStore(settings.aurora_store_path.with_name("outdoors.sqlite3")),
                images,
                purpose=spending_purpose,
                planner=responder.plan_outdoor_check,
            )
            if settings.aurora_channel_id
            else None
        ),
        scenes=RequestedScenes(scene_store, images, spending_purpose),
        participation=participation,
        attention=attention,
        readiness=readiness,
        intents=intents,
        learning=learning,
        photos=photos,
        distiller=GraphDistiller(learning, responder, clock=learning.clock) if learning else None,
        allowed_mentions=discord.AllowedMentions.none(),
    )


def main() -> None:
    load_dotenv()
    try:
        settings = Settings.from_env()
    except ConfigurationError as error:
        logging.basicConfig(level=logging.ERROR, format="%(levelname)s %(name)s %(message)s")
        logger.error("Invalid configuration: %s", error)
        raise SystemExit(2) from None

    logging.basicConfig(
        level=settings.log_level,
        format="%(asctime)s %(levelname)s %(name)s %(message)s",
        force=True,
    )
    logger.info("Starting Trubot model=%s", settings.openai_model)
    try:
        client = build_client(settings)
    except BudgetError as error:
        logger.error("Cannot start with unsafe usage ledger: %s", type(error).__name__)
        raise SystemExit(2) from None
    client.run(settings.discord_token, log_handler=None)
