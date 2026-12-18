import os
import sys
import types
import pytest
from unittest.mock import patch
from src.agents.llm_factory import get_llm, get_embeddings
from langchain_openai import ChatOpenAI
from langchain_google_genai import ChatGoogleGenerativeAI
from langchain_openai import OpenAIEmbeddings
from langchain_google_genai import GoogleGenerativeAIEmbeddings

def test_get_llm_vllm_default(monkeypatch):
    monkeypatch.delenv("LLM_PROVIDER", raising=False)
    llm = get_llm()
    assert isinstance(llm, ChatOpenAI)
    assert llm.model_name == "mistralai/Mixtral-8x7B-Instruct-v0.1"

def test_get_llm_vllm_multimodal(monkeypatch):
    monkeypatch.delenv("LLM_PROVIDER", raising=False)
    llm = get_llm(agent_type="multimodal")
    assert isinstance(llm, ChatOpenAI)
    assert llm.model_name == "llava-hf/llava-1.5-7b-hf"

def test_get_llm_gemini(monkeypatch):
    monkeypatch.setenv("LLM_PROVIDER", "gemini")
    monkeypatch.setenv("GOOGLE_API_KEY", "fake_key")
    monkeypatch.setenv("GEMINI_MODEL", "gemini-1.5-pro")
    llm = get_llm()
    assert isinstance(llm, ChatGoogleGenerativeAI)
    assert llm.model == "gemini-1.5-pro"

def test_get_embeddings_vllm_default(monkeypatch):
    monkeypatch.delenv("EMBEDDING_PROVIDER", raising=False)
    monkeypatch.delenv("LLM_PROVIDER", raising=False)
    embeddings = get_embeddings()
    assert isinstance(embeddings, OpenAIEmbeddings)

def test_get_embeddings_local(monkeypatch):
    monkeypatch.setenv("EMBEDDING_PROVIDER", "local")
    monkeypatch.setenv("EMBEDDING_MODEL", "BAAI/bge-small-en-v1.5")

    class FakeHuggingFaceEmbeddings:
        def __init__(self, *args, **kwargs):
            self.kwargs = kwargs

    fake_torch = types.ModuleType("torch")
    fake_torch.cuda = types.SimpleNamespace(is_available=lambda: False)
    fake_hf = types.ModuleType("langchain_huggingface")
    fake_hf.HuggingFaceEmbeddings = FakeHuggingFaceEmbeddings

    with patch.dict(
        sys.modules,
        {"torch": fake_torch, "langchain_huggingface": fake_hf},
    ):
        embeddings = get_embeddings()
        assert isinstance(embeddings, FakeHuggingFaceEmbeddings)

def test_get_embeddings_gemini(monkeypatch):
    monkeypatch.setenv("EMBEDDING_PROVIDER", "gemini")
    monkeypatch.setenv("GOOGLE_API_KEY", "fake_key")
    monkeypatch.setenv("EMBEDDING_MODEL", "models/gemini-embedding-001")
    embeddings = get_embeddings()
    assert isinstance(embeddings, GoogleGenerativeAIEmbeddings)


def test_get_embeddings_unsupported_provider_raises(monkeypatch):
    monkeypatch.setenv("EMBEDDING_PROVIDER", "bogus_provider")
    with pytest.raises(ValueError, match="Unsupported embedding_provider"):
        get_embeddings()


def test_get_embeddings_gemini_missing_key_raises(monkeypatch):
    monkeypatch.setenv("EMBEDDING_PROVIDER", "gemini")
    monkeypatch.delenv("GOOGLE_API_KEY", raising=False)
    with pytest.raises(ValueError, match="GOOGLE_API_KEY"):
        get_embeddings()


def test_get_llm_planner_uses_config_temperature_when_none(monkeypatch):
    from src import config

    monkeypatch.setenv("LLM_PROVIDER", "vllm")
    monkeypatch.setitem(config.config["planner"], "temperature", 0.0)
    llm = get_llm(role="planner", temperature=None)
    assert llm.temperature == 0.0


def test_get_llm_openrouter_qwen4_and_minimax(monkeypatch):
    monkeypatch.setenv("LLM_PROVIDER", "openrouter")
    monkeypatch.setenv("OPENROUTER_API_KEY", "or_key_123")
    monkeypatch.setenv("OPENROUTER_MODEL", "qwen/qwen4-max")

    llm_qwen = get_llm()
    assert isinstance(llm_qwen, ChatOpenAI)
    assert llm_qwen.model_name == "qwen/qwen4-max"

    monkeypatch.setenv("OPENROUTER_MODEL", "minimax/minimax-m4")
    llm_mm = get_llm(agent_type="multimodal")
    assert isinstance(llm_mm, ChatOpenAI)
    assert llm_mm.model_name == "minimax/minimax-m4"


def test_get_llm_dashscope_alias_and_minimax_direct(monkeypatch):
    monkeypatch.setenv("LLM_PROVIDER", "qwen")
    monkeypatch.setenv("DASHSCOPE_API_KEY", "ds_key_123")
    llm_ds = get_llm()
    assert isinstance(llm_ds, ChatOpenAI)
    assert llm_ds.model_name == "qwen4-max"

    monkeypatch.setenv("LLM_PROVIDER", "minimax")
    monkeypatch.setenv("MINIMAX_API_KEY", "mm_key_123")
    llm_mm = get_llm()
    assert isinstance(llm_mm, ChatOpenAI)
    assert llm_mm.model_name == "MiniMax-M4"


def test_get_llm_per_role_overrides_env_and_config(monkeypatch):
    from src import config

    monkeypatch.setenv("LLM_PROVIDER", "gemini")
    monkeypatch.setenv("GOOGLE_API_KEY", "gem_key")
    monkeypatch.setenv("CRITIC_LLM_PROVIDER", "openrouter")
    monkeypatch.setenv("CRITIC_LLM_MODEL", "qwen/qwen4-max")
    monkeypatch.setenv("OPENROUTER_API_KEY", "or_key")

    planner_llm = get_llm(role="planner")
    critic_llm = get_llm(agent_type="multimodal", role="critic")
    assert isinstance(planner_llm, ChatGoogleGenerativeAI)
    assert isinstance(critic_llm, ChatOpenAI)
    assert critic_llm.model_name == "qwen/qwen4-max"

    # Config-driven role override with extra_body and omit_temperature
    monkeypatch.delenv("CRITIC_LLM_PROVIDER", raising=False)
    monkeypatch.delenv("CRITIC_LLM_MODEL", raising=False)
    monkeypatch.setitem(
        config.config,
        "agents",
        {
            "executor": {
                "provider": "openrouter",
                "model": "minimax/minimax-m4",
                "omit_temperature": True,
                "extra_body": {"reasoning": {"effort": "high"}},
            }
        },
    )
    exec_llm = get_llm(role="executor", temperature=0.2)
    assert isinstance(exec_llm, ChatOpenAI)
    assert exec_llm.model_name == "minimax/minimax-m4"
    assert exec_llm.extra_body == {"reasoning": {"effort": "high"}}


def test_get_llm_missing_cloud_api_key_raises(monkeypatch):
    monkeypatch.setenv("LLM_PROVIDER", "openrouter")
    monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)
    with pytest.raises(ValueError, match="OPENROUTER_API_KEY"):
        get_llm()


def test_importing_llm_factory_does_not_eagerly_import_torch():
    import subprocess
    import sys

    proc = subprocess.run(
        [
            sys.executable,
            "-c",
            "import sys; import src.agents.llm_factory; assert 'torch' not in sys.modules",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, f"torch imported eagerly: {proc.stderr}"


def test_get_llm_vertexai_and_alias_with_adc_project(monkeypatch):
    import google.auth.credentials as gac

    monkeypatch.setenv("LLM_PROVIDER", "vertex")
    monkeypatch.setenv("GCP_PROJECT_ID", "my-eeg-project")
    monkeypatch.setenv("VERTEX_AI_LOCATION", "europe-west4")
    monkeypatch.delenv("GOOGLE_API_KEY", raising=False)

    captured: dict = {}

    class FakeChatGemini:
        def __init__(self, **kwargs):
            captured.update(kwargs)
            self.model = kwargs.get("model")

    monkeypatch.setattr("src.agents.llm_factory.ChatGoogleGenerativeAI", FakeChatGemini)
    llm = get_llm(role="planner", temperature=0.1)
    assert llm.model == "gemini-2.5-flash"
    assert captured["vertexai"] is True
    assert captured["project"] == "my-eeg-project"
    assert captured["location"] == "europe-west4"
    assert captured["temperature"] == 0.1
    assert "google_api_key" not in captured

    # Verify real langchain_google_genai instantiation accepts these kwargs offline
    real_llm = ChatGoogleGenerativeAI(
        model="gemini-2.5-flash",
        vertexai=True,
        project="my-eeg-project",
        location="europe-west4",
        credentials=gac.AnonymousCredentials(),
        temperature=0.0,
    )
    assert real_llm.vertexai is True
    assert real_llm.project == "my-eeg-project"


def test_get_llm_vertexai_missing_project_raises(monkeypatch):
    monkeypatch.setenv("LLM_PROVIDER", "vertexai")
    for var in ("VERTEX_AI_PROJECT", "GCP_PROJECT_ID", "GOOGLE_CLOUD_PROJECT"):
        monkeypatch.delenv(var, raising=False)
    with pytest.raises(ValueError, match="VERTEX_AI_PROJECT"):
        get_llm()


def test_get_embeddings_vertexai_and_missing_project(monkeypatch):
    import google.auth.credentials as gac

    monkeypatch.setenv("EMBEDDING_PROVIDER", "google_vertexai")
    monkeypatch.setenv("EMBEDDING_MODEL", "models/gemini-embedding-001")
    monkeypatch.setenv("VERTEX_AI_PROJECT", "my-emb-proj")
    monkeypatch.setenv("GCP_REGION", "europe-west1")
    monkeypatch.delenv("GOOGLE_API_KEY", raising=False)

    captured: dict = {}

    class FakeVertexEmbeddings:
        def __init__(self, **kwargs):
            captured.update(kwargs)

    with patch("langchain_google_genai.GoogleGenerativeAIEmbeddings", FakeVertexEmbeddings):
        get_embeddings()

    assert captured["vertexai"] is True
    assert captured["project"] == "my-emb-proj"
    assert captured["location"] == "europe-west1"
    assert captured["model"] == "models/gemini-embedding-001"

    real_emb = GoogleGenerativeAIEmbeddings(
        model="models/gemini-embedding-001",
        vertexai=True,
        project="my-emb-proj",
        location="europe-west1",
        credentials=gac.AnonymousCredentials(),
    )
    assert real_emb.vertexai is True

    monkeypatch.setenv("EMBEDDING_PROVIDER", "vertexai")
    for var in ("VERTEX_AI_PROJECT", "GCP_PROJECT_ID", "GOOGLE_CLOUD_PROJECT"):
        monkeypatch.delenv(var, raising=False)
    with pytest.raises(ValueError, match="VERTEX_AI_PROJECT"):
        get_embeddings()


def test_vertexai_empty_model_raises_and_config_json_no_redundant_role_provider(monkeypatch):
    import json
    from src import config

    cfg_path = os.path.join(config.PROJECT_ROOT, "config.json")
    with open(cfg_path, "r", encoding="utf-8") as f:
        disk_cfg = json.load(f)
    for role_name in ("planner", "executor", "critic"):
        assert "provider" not in disk_cfg["agents"][role_name]

    monkeypatch.setenv("LLM_PROVIDER", "vertexai")
    monkeypatch.setenv("GCP_PROJECT_ID", "my-eeg-project")
    monkeypatch.setitem(config.config, "vertexai_model", "")
    monkeypatch.setitem(config.config, "gemini_model", "")
    with pytest.raises(ValueError, match="No model configured"):
        get_llm()
