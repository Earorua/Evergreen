import os

BASE_DIR = os.path.dirname(os.path.abspath(__file__))

SECRET_KEY = os.environ.get('SECRET_KEY', 'elder-care-dev-key-change-in-prod')
DATABASE = os.environ.get('DATABASE', os.path.join(BASE_DIR, 'elder_care.db'))

# Set OPENROUTER_API_KEY in your environment or paste it here before using the AI Agent.
OPENROUTER_API_KEY = os.environ.get('OPENROUTER_API_KEY', '')
OPENROUTER_BASE_URL = os.environ.get('OPENROUTER_BASE_URL', 'https://openrouter.ai/api/v1')
# Pin open-weight releases so the Agent and the benchmark use the same IDs.
# The first entry is the default. Reasoning requirements come from OpenRouter's /models.
OPENROUTER_MODELS = {
    'deepseek/deepseek-v4-pro-0813': {'label': 'DeepSeek V4 Pro 0813'},
    'moonshotai/kimi-k3.1-pro': {'label': 'Kimi K3.1 Pro'},
    'deepseek/deepseek-v4.1-flash-1214': {'label': 'DeepSeek V4.1 Flash 1214'},
    'z-ai/glm-5.4': {'label': 'GLM-5.4', 'reasoning_required': True},
    'qwen/qwen4-35b-a3b': {'label': 'Qwen4 35B A3B'},
    'qwen/qwen3.8-2.4t-a95b': {'label': 'Qwen3.8 2.4T A95B', 'reasoning_required': True},
    'minimax/minimax-m3.1-flash': {'label': 'MiniMax M3.1 Flash', 'reasoning_required': True},
    'tencent/hy4': {'label': 'Tencent Hy4'},
    'xiaomi/mimo-v2.6-pro': {'label': 'Xiaomi MiMo-V2.6-Pro'},
}
OPENROUTER_MODEL_OPTIONS = list(OPENROUTER_MODELS)
DEFAULT_OPENROUTER_MODEL = OPENROUTER_MODEL_OPTIONS[0]
OPENROUTER_MODEL = os.environ.get('OPENROUTER_MODEL', '').strip() or DEFAULT_OPENROUTER_MODEL
OPENROUTER_TIMEOUT = int(os.environ.get('OPENROUTER_TIMEOUT', '120'))
OPENROUTER_MAX_RETRIES = int(os.environ.get('OPENROUTER_MAX_RETRIES', '2'))
OPENROUTER_DISABLE_ENV_PROXY = os.environ.get('OPENROUTER_DISABLE_ENV_PROXY', '1').lower() not in ('0', 'false', 'no')

# Backward-compatible aliases for any local code that still reads the previous names.
SILICONFLOW_API_KEY = OPENROUTER_API_KEY
SILICONFLOW_BASE_URL = OPENROUTER_BASE_URL
SILICONFLOW_MODEL = OPENROUTER_MODEL
SILICONFLOW_TIMEOUT = OPENROUTER_TIMEOUT
SILICONFLOW_MAX_RETRIES = OPENROUTER_MAX_RETRIES
SILICONFLOW_DISABLE_ENV_PROXY = OPENROUTER_DISABLE_ENV_PROXY
AGENT_ROW_LIMIT = int(os.environ.get('AGENT_ROW_LIMIT', '200'))
