from __future__ import annotations

import json

from .db_compaction import compact_before_server_start, offline_maintenance_enabled
from .retired_models import remove_retired_model_artifacts


def main() -> int:
    enabled = offline_maintenance_enabled()
    print(f'cold_compaction: checking database; enabled={enabled}', flush=True)
    result = compact_before_server_start(allow_compaction=enabled)
    print('cold_compaction: ' + json.dumps(result), flush=True)
    if result.get('status') == 'database_missing':
        return 1
    if enabled:
        print('retired_models: cleanup starting', flush=True)
        try:
            print('retired_models: ' + json.dumps(remove_retired_model_artifacts()), flush=True)
        except Exception as exc:
            # Retirement policy still excludes these engines; stale artifacts
            # are not a reason to prevent the energy controller from starting.
            print('retired_models: cleanup failed: ' + repr(exc), flush=True)
    else:
        print('retired_models: optional cleanup deferred', flush=True)
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
