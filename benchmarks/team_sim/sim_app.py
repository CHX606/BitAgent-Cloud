"""团队模拟用的 BitAgent 后端：全新的 sqlite 库和工作目录，模拟一个团队第一次部署。

uvicorn sim_app:app --app-dir benchmarks/team_sim --port 18300
"""

import os
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[2]
RUN = ROOT / "workspaces_runtime" / "team_sim"
RUN.mkdir(parents=True, exist_ok=True)
os.chdir(ROOT)
sys.path.insert(0, str(ROOT / "services" / "agent" / "src"))

from bit_agent.cloud.http_app import create_cloud_app  # noqa: E402

app = create_cloud_app(
    database_url=f"sqlite:///{(RUN / 'team.db').as_posix()}",
    workspace_root=RUN / "ws",
    warm_pool_size=4,
    demo_password="",
    admin_users=[],
    start_mail_worker=False,
    start_maintenance=True,  # 心跳、接管中断任务等后台维护（生产默认开启）
)
