"""BitAgent Cloud 后端启动入口（uvicorn bit_agent.cloud_api:app --port 18200）。"""

from bit_agent.cloud.http_app import create_cloud_app

app = create_cloud_app()
