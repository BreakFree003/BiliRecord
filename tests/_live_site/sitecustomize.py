"""E2E 测试进程启动时安装后处理外部服务替身。

测试把 ``tests/_live_site`` 与仓库根加入 ``PYTHONPATH``，并设
``BILIREC_E2E_POST_MOCK=1``。本文件在 ``site`` 阶段运行：
- 本文件在 ``PYTHONPATH`` 里会遮住解释器自带的 ``sitecustomize.py``（Homebrew
  Python 用它把 ``/opt/homebrew/lib/python3.14/site-packages`` 加进 ``sys.path``），
  所以先按原位置执行自带的那份，保持解释器原有的 site 行为，再装替身；
- 只在 env 明确开启时安装，普通测试/生产进程不受影响；
- 只替换 ``bilirec.post.*`` 的外部服务边界（``biliapi.urlopen``、
  ``upload._new_session``、``feishu.PUBLISH_SCRIPT``），不动 ``bilirec.bili``
  （录制侧由 tests/_live_daemon.py 负责）；
- 在 daemon 父进程与 post job 子进程里都安全：父进程里只是把模块边界换成
  内存假实现，不会发生任何外部请求；子进程继承同一个 env 后同样安装。
"""

import os
import runpy
import sys
from pathlib import Path


def _run_original_sitecustomize():
    here = Path(__file__).resolve()
    version = f"python{sys.version_info.major}.{sys.version_info.minor}"
    seen = set()
    for prefix in (getattr(sys, "base_prefix", ""), getattr(sys, "base_exec_prefix", "")):
        if not prefix:
            continue
        candidate = Path(prefix) / "lib" / version / "sitecustomize.py"
        try:
            resolved = candidate.resolve()
        except OSError:
            continue
        if resolved == here or resolved in seen or not resolved.is_file():
            continue
        seen.add(resolved)
        runpy.run_path(str(resolved))


_run_original_sitecustomize()

if os.environ.get("BILIREC_E2E_POST_MOCK") == "1":
    # 安装失败必须让进程启动失败：静默继续会落到真实 B 站/飞书网络。
    import _live_post_mock

    _live_post_mock.install()
