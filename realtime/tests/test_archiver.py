import json
from datetime import UTC, datetime, timedelta, timezone
from unittest.mock import Mock

import httpx
import pyarrow as pa
import pyarrow.parquet as pq
import pytest

from vyana_rt.archiver import HOUR, SCHEMAS, TIMESTAMP, QuestDB, archive, utc_hour


def test_utc_hour():
    tz = timezone(timedelta(hours=5, minutes=30))
    assert utc_hour(datetime(2025, 12, 2, 0, 12, 33, tzinfo=tz)) == datetime(2025, 12, 1, 18, tzinfo=UTC)


def test_questdb_csv_schema_and_half_open_query():
    start = datetime(2025, 12, 2, 1, tzinfo=UTC)
    end = start + HOUR

    def respond(request):
        assert request.url.path == "/exp"
        query = request.url.params["query"]
        assert "ts >= '2025-12-02T01:00:00.000000Z'" in query
        assert "ts < '2025-12-02T02:00:00.000000Z'" in query
        return httpx.Response(200, text=(
            '"ts","iid","end_ts","kind","name","seq","received_at"\r\n'
            '"2025-12-02T01:00:00.123456Z","user","2025-12-02T01:10:00Z",'
            '"meditation","Quiet, morning",12,"2025-12-02T01:15:00Z"\r\n'
        ))

    with httpx.Client(base_url="http://questdb", transport=httpx.MockTransport(respond)) as client:
        rows = QuestDB(client).fetch("sessions", start, end)
    assert rows.schema == SCHEMAS["sessions"]
    assert rows["ts"][0].as_py() == start.replace(microsecond=123456)
    assert rows["name"][0].as_py() == "Quiet, morning"


def fake_source(first, values):
    def fetch(name, start, end):
        assert end - start == HOUR
        rows = [{"ts": start, "iid": "user", "metric": "hr", "value": value,
                 "seq": seq, "received_at": end} for seq, value in enumerate(values, start=1)]
        return pa.Table.from_pylist(rows if name == "vitals" else [], schema=SCHEMAS[name])

    def occupied(start, end):
        cursor = utc_hour(first)
        result = set()
        while cursor < end:
            if start is None or cursor >= start:
                result.add(cursor)
            cursor += HOUR
        return result

    return Mock(occupied_hours=Mock(side_effect=occupied), fetch=Mock(side_effect=fetch))


def test_idempotent_archive_and_watermark(tmp_path):
    start = datetime(2025, 12, 1, 23, tzinfo=UTC)
    now = start + 2 * HOUR + timedelta(minutes=8)
    values = [66.0, 71.0]
    source = fake_source(start + timedelta(minutes=13), values)

    assert archive(source, tmp_path, now=now) == 2
    assert all(call.args[2] <= utc_hour(now) for call in source.fetch.call_args_list)
    assert {file.name for file in (tmp_path / "vitals").glob("**/*.parquet")} == {
        "hour=23.parquet", "hour=00.parquet"
    }
    assert sorted(path.name for path in tmp_path.iterdir() if path.is_dir()) == sorted(SCHEMAS)
    file = tmp_path / "vitals/date=2025-12-01/hour=23.parquet"
    assert pq.ParquetFile(file).schema_arrow.field("ts").type == TIMESTAMP
    state = json.loads((tmp_path / "_state.json").read_text())
    assert state == {"next_hour": "2025-12-02T01:00:00.000000Z"}

    source.fetch.reset_mock()
    assert archive(source, tmp_path, now=now) == 0
    source.fetch.assert_not_called()
    values[:] = [73.0]
    for _ in range(2):
        assert archive(source, tmp_path, now=now, since=start) == 2
        assert pq.ParquetFile(file).read()["value"].to_pylist() == [73.0]
        assert json.loads((tmp_path / "_state.json").read_text()) == state


def test_watermark_retries_incomplete_hour_and_refreshes_recent_closed_hours(tmp_path):
    start = datetime(2025, 12, 2, tzinfo=UTC)
    source = fake_source(start, [65.0])
    fetch = source.fetch.side_effect

    def fail_on_devices(name, begin, end):
        if name == "devices" and begin == start + HOUR:
            raise OSError("export failed")
        return fetch(name, begin, end)

    source.fetch.side_effect = fail_on_devices
    with pytest.raises(OSError, match="export failed"):
        archive(source, tmp_path, now=start + 2 * HOUR)
    state_path = tmp_path / "_state.json"
    assert json.loads(state_path.read_text())["next_hour"] == "2025-12-02T01:00:00.000000Z"

    source.fetch.side_effect = fetch
    source.fetch.reset_mock()
    assert archive(source, tmp_path, now=start + 2 * HOUR, lookback_hours=1) == 2
    assert source.fetch.call_args_list[0].args == ("vitals", start, start + HOUR)
    assert json.loads(state_path.read_text())["next_hour"] == "2025-12-02T02:00:00.000000Z"


def test_empty_database_has_no_watermark(tmp_path):
    source = Mock(occupied_hours=Mock(return_value=set()))
    assert archive(source, tmp_path, now=datetime(2025, 12, 2, tzinfo=UTC)) == 0
    source.fetch.assert_not_called()
    assert not (tmp_path / "_state.json").exists()


def test_archiving_sparse_hours_and_deleted_source_rows(tmp_path):
    epoch = datetime(1970, 1, 1, tzinfo=UTC)
    recent = datetime(2025, 12, 2, tzinfo=UTC)
    values = [65.0]
    source = fake_source(recent, values)
    source.occupied_hours.side_effect = None
    source.occupied_hours.return_value = {epoch, recent}

    assert archive(source, tmp_path, now=recent + 3 * HOUR) == 2
    assert source.fetch.call_count == 2 * len(SCHEMAS)
    assert json.loads((tmp_path / "_state.json").read_text())["next_hour"] == "2025-12-02T03:00:00.000000Z"

    values.clear()
    source.occupied_hours.return_value = set()
    assert archive(source, tmp_path, now=recent + 3 * HOUR, since=epoch) == 2
    assert not pq.ParquetFile(tmp_path / "vitals/date=1970-01-01/hour=00.parquet").read().num_rows
