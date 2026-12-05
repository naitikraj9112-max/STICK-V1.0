"""Unit tests for MemoryManager, Orchestrator policies, SessionManager, and HTTP validation."""

from datetime import datetime, timedelta, timezone
from http.client import HTTPConnection
from threading import Thread
from unittest.mock import patch

from critic import CriticDecision
from demo_memory import InMemoryRepository
from memory import MemoryManager
from memory.repository import UnavailableMemoryRepository
from orchestrator import PresentationOrchestrator
from presentation_cover import is_cover_scene
from presentation_generator import PresentationGenerator
from semantic_detector import UpdateDecision
from session_manager import SessionManager
from communication.server import start_communication_server


class StubDetector:
    def __init__(self, decision: UpdateDecision):
        self.decision = decision

    def detect(self, _previous, _latest):
        return self.decision


class RejectingCritic:
    def __init__(self, fail_second: bool = True):
        self.calls = 0
        self.fail_second = fail_second

    def review(self, _decision, _context):
        self.calls += 1
        if self.fail_second and self.calls > 1:
            return CriticDecision(approved=False, reason="still weak", suggestions=["short"], issue="focus")
        return CriticDecision(approved=False, reason="needs focus", suggestions=["tighten title"], issue="focus")


def simple_planner(transcript, state, refinement_feedback=None, **_kwargs):
    title = "Refined Title" if refinement_feedback else "Initial Title"
    action = "replace" if is_cover_scene(state.get("current_scene")) else "start_new_scene"
    return {
        "action": action,
        "kind": "pipeline" if action == "start_new_scene" else "hero",
        "title": title,
        "subtitle": transcript[:80],
        "cards": ["Capture", "Plan", "Export"] if action == "start_new_scene" else [],
        "metrics": [],
        "primary_idea": "Core idea",
        "presentation_stage": "architecture" if action == "start_new_scene" else "introduction",
    }


def test_memory_manager_working_preferences_and_lexical_retrieval():
    manager = MemoryManager(repository=InMemoryRepository(), user_id="u1", presentation_id="p1", session_id="s1")
    manager.remember("current_topic", "Distributed systems architecture")
    assert manager.retrieve("current_topic") == "Distributed systems architecture"

    assert manager.remember_explicit_preference("I prefer concise slides with dark theme.") is True
    prefs = manager.get_preferences()
    assert "concise slides with dark theme" in prefs["slide_style"]

    manager.store_presentation_memory({"topic": "architecture", "detail": "Kafka event bus"}, importance=0.9)
    hits = manager.get_relevant_memory("architecture Kafka event bus")
    assert any("Kafka" in str(item["content"]) for item in hits)

    manager.clear_session()
    assert manager.retrieve("current_topic") is None
    assert manager.get_preferences()  # Durable user preferences survive session clear


def test_unavailable_memory_repository_degrades_gracefully():
    manager = MemoryManager(repository=UnavailableMemoryRepository())
    assert manager.health() == "unavailable"
    assert manager.get_relevant_memory("anything") == []
    manager.remember("key", "value")
    assert manager.retrieve("key") is None


def test_orchestrator_does_not_bypass_repetition_gate():
    planner_calls = []

    def tracking_planner(transcript, state, **kwargs):
        planner_calls.append(transcript)
        return simple_planner(transcript, state, **kwargs)

    orchestrator = PresentationOrchestrator(
        planner=tracking_planner,
        semantic_detector=StubDetector(
            UpdateDecision(
                should_plan=False,
                reason="Repeated point",
                approved_content="",
                update_type="repetition",
            )
        ),
        memory_manager=MemoryManager(repository=InMemoryRepository(), session_id="rep-test"),
        presentation_generator=PresentationGenerator(session_id="rep-test", adapter=None),
        session_id="rep-test",
    )
    result = orchestrator.receive_transcript("Let me repeat those exact same points again right now", "rep-1", True)
    assert result["planned"] is False
    assert planner_calls == []


def test_orchestrator_critic_refinement_and_fallback():
    orchestrator = PresentationOrchestrator(
        planner=simple_planner,
        semantic_detector=StubDetector(
            UpdateDecision(
                should_plan=True,
                reason="New architecture section",
                approved_content="Walk through the architecture pipeline",
                update_type="new_concept",
            )
        ),
        critic=RejectingCritic(fail_second=True),
        memory_manager=MemoryManager(repository=InMemoryRepository(), session_id="critic-test"),
        presentation_generator=PresentationGenerator(session_id="critic-test", adapter=None),
        session_id="critic-test",
    )
    # Seed initial slide so should_run_critic triggers on start_new_scene/pipeline
    orchestrator.receive_transcript("Welcome to Stick product introduction", "seed-1", True)
    result = orchestrator.receive_transcript("Our architecture streams audio through Kafka and DeepSeek", "arch-2", True)
    assert result["scene_updated"] is True
    assert result.get("refined") is True
    assert result.get("refinement_fallback") is True
    assert result["scene"]["content"]["title"] == "Initial Title"


def test_session_manager_cleanup_evicts_stale_sessions():
    manager = SessionManager()
    with patch("session_manager.PresentationOrchestrator") as orch_cls:
        stale = manager.create()
        active = manager.create()

        stale.status = "disconnected"
        stale.updated_at = datetime.now(timezone.utc) - timedelta(hours=2)

        active.status = "active"
        active.updated_at = datetime.now(timezone.utc) - timedelta(hours=2)

        removed = manager.cleanup_stale_sessions(max_idle_seconds=3600.0)
        assert removed == 1
        assert manager.get(stale.session_id) is None
        assert manager.get(active.session_id) is active
        orch_cls.return_value.finalize_session.assert_called_once()


def test_server_rejects_oversized_json_and_reports_health():
    manager = SessionManager()
    with patch("communication.server.DEEPSEEK_API_KEY", "sk-test"), \
         patch("communication.server.SARVAM_API_KEY", ""), \
         patch("auth.DATABASE_URL", ""), \
         patch("session_manager.DATABASE_URL", ""), \
         patch.object(manager, "sample_memory_health", return_value="not_configured"):
        server = start_communication_server(manager, host="127.0.0.1", port=18012, block=False)
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            conn = HTTPConnection("127.0.0.1", 18012, timeout=5)
            conn.request("GET", "/health")
            health_resp = conn.getresponse()
            body = health_resp.read().decode("utf-8")
            assert health_resp.status == 200
            assert '"database_configured"' in body
            assert '"renderer_available"' in body

            # Oversized Content-Length should be rejected with 413 before reading unbounded bytes
            conn2 = HTTPConnection("127.0.0.1", 18012, timeout=5)
            conn2.putrequest("POST", "/session")
            conn2.putheader("Content-Type", "application/json")
            conn2.putheader("Content-Length", str(2 * 1024 * 1024))
            conn2.endheaders()
            resp2 = conn2.getresponse()
            resp2.read()
            assert resp2.status == 413
        finally:
            server.shutdown()
            server.server_close()
