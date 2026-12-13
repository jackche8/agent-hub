"""L1 -> L2 migration stub blocking legacy detached workers after package upgrade."""

import sys
from contextlib import closing
from pathlib import Path

from ..logic.common import Paths
from ..logic.sessions import Sessions

UPGRADE_ERROR = {
    "code": "UPGRADE_REQUIRED",
    "message": "Agent Hub 已升级为常驻服务，请重启本会话的 MCP 连接。",
}


def main(argv: list[str] | None = None) -> int:
    args = sys.argv[1:] if argv is None else argv
    if len(args) < 4:
        return 2
    project, data, _aid, key = args[:4]
    with closing(Sessions(Paths(Path(project), Path(data)))) as store:
        store.finish(key, "error", error=dict(UPGRADE_ERROR))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
