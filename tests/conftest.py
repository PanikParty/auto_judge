import pytest

from judgebot.app import Components
from judgebot.chatbot import ChatService, fake_chat_responder
from judgebot.judge import Judge, fake_judge_responder
from judgebot.kb import KnowledgeBase
from judgebot.llm import FakeBackend
from judgebot.store import Store
from judgebot.survey import SurveyConfig, SurveyPolicy


@pytest.fixture
def store():
    s = Store(":memory:")
    yield s
    s.close()


@pytest.fixture
def kb():
    return KnowledgeBase.from_dir()


@pytest.fixture
def components(store, kb):
    return Components(
        store=store,
        chat=ChatService(store, FakeBackend(fake_chat_responder, "fake-chat"), kb),
        judge=Judge(store, FakeBackend(fake_judge_responder, "fake-judge")),
        policy=SurveyPolicy(store, SurveyConfig(every_n_turns=3, idle_timeout_s=600,
                                                cooldown_s=86400)),
    )
