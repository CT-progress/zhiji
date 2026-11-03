"""测试会话级 conftest。

仅在本仓库受限沙箱里把 pytest 的临时根从 ``AppData`` 重定向到项目内
``tmp/pytest-sb``，避免会话启动时清理旧 ``garbage-*`` 目录触发批量删除护栏。

只在设置了 ``ZHIJI_TEST_TMP_REDIRECT=1`` 时生效；平时本地直接 ``pytest`` 不改变任何行为。
"""

from __future__ import annotations

import os
import tempfile

if os.environ.get("ZHIJI_TEST_TMP_REDIRECT"):
    _SB_ROOT = os.path.abspath(
        os.path.join(os.path.dirname(__file__), "..", "tmp", "pytest-sb")
    )
    os.makedirs(_SB_ROOT, exist_ok=True)
    # 在 pytest tmpdir 插件初始化前改掉 gettempdir() 的返回值，
    # 这样它的旧 run 垃圾清理只会扫项目内目录，不再碰 AppData。
    tempfile.tempdir = _SB_ROOT
