"""The data API stood in for: CetaResearch.query runs as it does, with only its HTTP calls stubbed."""

import io

from lib.cr_client import CetaResearch


def parquet_bytes(df):
    buf = io.BytesIO()
    df.write_parquet(buf)
    return buf.getvalue()


def stub_queries(monkeypatch, answer):
    """Every CetaResearch.query gets answer(sql, format) as its data, task ids task-1, task-2, ... and no
    network call. Returns the list of SQL sent, in order."""
    sent = []

    def submit(self, sql, **kwargs):
        sent.append(sql)
        return f"task-{len(sent)}"
    monkeypatch.setenv("CR_API_KEY", "test-only")
    monkeypatch.setattr(CetaResearch, "_tier_limits", lambda self: None)
    monkeypatch.setattr(CetaResearch, "_submit", submit)
    monkeypatch.setattr(CetaResearch, "_poll", lambda self, *a, **k: {"status": "completed", "artifactId": "a"})
    monkeypatch.setattr(CetaResearch, "_download", lambda self, task, format="json": answer(sent[-1], format))
    return sent
