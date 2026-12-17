"""Bounded time-series storage for 24-hour host and container metrics."""


def _pct(used, total):
    return round(used / total * 100, 2) if total > 0 else 0.0


def _rate(prev_row, cur_row, field):
    if prev_row is None or cur_row["container"] != prev_row["container"]:
        return 0.0
    dt = cur_row["ts"] - prev_row["ts"]
    delta = cur_row[field] - prev_row[field]
    if dt <= 0 or delta < 0:
        return 0.0
    return round(delta / dt, 2)


class MetricsStore:
    def __init__(self, db, retention_seconds=86400):
        self.db = db
        self.retention_seconds = retention_seconds

    def record(self, ts, system_sample, container_samples=()):
        cutoff = ts - self.retention_seconds
        with self.db.transaction() as conn:
            conn.execute(
                "INSERT OR REPLACE INTO system_metrics "
                "(ts, cpu_pct, cpu_count, mem_used_bytes, mem_total_bytes, disk_used_bytes, disk_total_bytes, load1, load5, load15) "
                "VALUES (?,?,?,?,?,?,?,?,?,?)",
                (
                    ts,
                    float(system_sample.get("cpu_pct", 0.0)),
                    int(system_sample.get("cpu_count", 1)),
                    int(system_sample.get("mem_used_bytes", 0)),
                    int(system_sample.get("mem_total_bytes", 0)),
                    int(system_sample.get("disk_used_bytes", 0)),
                    int(system_sample.get("disk_total_bytes", 0)),
                    float(system_sample.get("load1", 0.0)),
                    float(system_sample.get("load5", 0.0)),
                    float(system_sample.get("load15", 0.0)),
                ),
            )
            if container_samples:
                conn.executemany(
                    "INSERT OR REPLACE INTO container_metrics "
                    "(ts, container, app_name, cpu_pct, mem_used_bytes, mem_limit_bytes, mem_pct, "
                    "net_rx_bytes, net_tx_bytes, block_read_bytes, block_write_bytes, pids) "
                    "VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                    [
                        (
                            ts,
                            c["container"],
                            c.get("app_name", ""),
                            float(c.get("cpu_pct", 0.0)),
                            int(c.get("mem_used_bytes", 0)),
                            int(c.get("mem_limit_bytes", 0)),
                            float(c.get("mem_pct", 0.0)),
                            int(c.get("net_rx_bytes", 0)),
                            int(c.get("net_tx_bytes", 0)),
                            int(c.get("block_read_bytes", 0)),
                            int(c.get("block_write_bytes", 0)),
                            int(c.get("pids", 0)),
                        )
                        for c in container_samples
                        if c.get("container")
                    ],
                )
            conn.execute("DELETE FROM system_metrics WHERE ts < ?", (cutoff,))
            conn.execute("DELETE FROM container_metrics WHERE ts < ?", (cutoff,))

    def system_history(self, since, until=None):
        query = "SELECT * FROM system_metrics WHERE ts >= ?"
        params = [since]
        if until is not None:
            query += " AND ts <= ?"
            params.append(until)
        query += " ORDER BY ts ASC"
        with self.db.transaction() as conn:
            rows = conn.execute(query, params).fetchall()
        return [
            {
                **dict(row),
                "mem_pct": _pct(row["mem_used_bytes"], row["mem_total_bytes"]),
                "disk_pct": _pct(row["disk_used_bytes"], row["disk_total_bytes"]),
            }
            for row in rows
        ]

    def container_history(self, since, *, app_name=None, container=None, until=None):
        if app_name:
            query = "SELECT * FROM container_metrics WHERE app_name = ? AND ts >= ?"
            params = [app_name, since]
        elif container:
            query = "SELECT * FROM container_metrics WHERE container = ? AND ts >= ?"
            params = [container, since]
        else:
            return []
        if until is not None:
            query += " AND ts <= ?"
            params.append(until)
        query += " ORDER BY ts ASC"
        with self.db.transaction() as conn:
            rows = conn.execute(query, params).fetchall()
        points = []
        prev = None
        for row in rows:
            item = dict(row)
            item["net_rx_rate"] = _rate(prev, item, "net_rx_bytes")
            item["net_tx_rate"] = _rate(prev, item, "net_tx_bytes")
            item["block_read_rate"] = _rate(prev, item, "block_read_bytes")
            item["block_write_rate"] = _rate(prev, item, "block_write_bytes")
            points.append(item)
            prev = item
        return points

    def latest_containers(self, since=0):
        with self.db.transaction() as conn:
            rows = conn.execute(
                "SELECT c.* FROM container_metrics c "
                "INNER JOIN (SELECT container, MAX(ts) AS max_ts FROM container_metrics WHERE ts >= ? GROUP BY container) latest "
                "ON c.container = latest.container AND c.ts = latest.max_ts "
                "ORDER BY (c.app_name = ''), c.app_name, c.container",
                (since,),
            ).fetchall()
        return [dict(row) for row in rows]

    def delete_app(self, app_name):
        with self.db.transaction() as conn:
            conn.execute("DELETE FROM container_metrics WHERE app_name = ?", (app_name,))
