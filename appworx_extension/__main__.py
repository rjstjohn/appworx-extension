"""AppWorx Extension 2.0 entry point.

One monitoring configuration = one AppWorx instance. The extension is
re-instantiated per config by the Dynatrace Extension Framework; state on
`self` is local to one instance/process.

Per poll we:
  1. authenticate (lazy + cached on the client)
  2. collect inventory (jobs, process-flows)         -> metrics
  3. collect task history (finished/failed)          -> metrics + bizevents
  4. collect backlog                                  -> metrics + bizevents
  5. collect master agent summary                     -> metrics + bizevent
  6. report endpoint reachability                     -> metric

The `seen_run_ids` set deduplicates bizevents within a single process lifetime.
On extension restart, the most recent `history_page_size` records will be
re-emitted once. Acceptable trade-off for v1; persistent dedup can be added
later if needed.
"""

from __future__ import annotations

import json
import logging
from typing import Any

from dynatrace_extension import Extension, Status, StatusValue

from .client import AppWorxClient, AppWorxConfig, AppWorxError

logger = logging.getLogger(__name__)

MAX_SEEN_RUN_IDS = 50_000  # cap memory; oldest entries dropped


class AppWorxExtension(Extension):
    def __init__(self, name: str = "appworx_extension"):
        super().__init__(name=name)
        self._clients: dict[str, AppWorxClient] = {}
        self._seen_run_ids: dict[str, set[str]] = {}

    # ----- framework hooks -----

    def query(self):
        """Called on each polling interval by the framework."""
        for endpoint_cfg in self.activation_config.get("endpoints_resolved", []):
            self._collect_one(endpoint_cfg)

    @property
    def activation_config(self) -> dict[str, Any]:
        """Resolve activation config into a normalised list of endpoint dicts.

        The schema places a single endpoint under `endpoint`. We wrap it into
        a list so that we can later extend to a list-of-endpoints schema
        without touching callers.
        """
        raw = self.activation.get("endpoint")
        if raw:
            return {"endpoints_resolved": [raw]}
        return {"endpoints_resolved": []}

    # ----- per-endpoint pipeline -----

    def _client_for(self, ep: dict[str, Any]) -> AppWorxClient:
        key = ep["base_url"]
        if key not in self._clients:
            self._clients[key] = AppWorxClient(
                AppWorxConfig(
                    display_name=ep["displayName"],
                    base_url=ep["base_url"],
                    username=ep["username"],
                    password=ep["password"],
                    verify_tls=ep.get("verify_tls", True),
                    request_timeout=ep.get("request_timeout", 30),
                    history_page_size=ep.get("history_page_size", 200),
                    history_path=ep.get("history_path", "/api/tasks/history"),
                    backlog_path=ep.get("backlog_path", "/api/tasks/backlog"),
                    agent_path=ep.get("agent_path", "/api/summary/agents/master"),
                    history_finished_status=ep.get(
                        "history_finished_status", "Finished"
                    ),
                    history_failed_status=ep.get("history_failed_status", "INACTIVE"),
                )
            )
        return self._clients[key]

    def _dims(self, ep: dict[str, Any], extra: dict[str, str] | None = None) -> dict[str, str]:
        client = self._client_for(ep)
        dims = {
            "appworx.instance": ep["displayName"],
            "appworx.host": client.cfg.host,
        }
        if extra:
            dims.update(extra)
        return dims

    def _collect_one(self, ep: dict[str, Any]) -> None:
        client = self._client_for(ep)
        base_dims = self._dims(ep)
        up = 1

        try:
            if ep.get("collect_jobs", True):
                self._collect_jobs(client, base_dims)
            if ep.get("collect_process_flows", True):
                self._collect_process_flows(client, base_dims)
            if ep.get("collect_history", True):
                self._collect_history(client, ep, base_dims)
            if ep.get("collect_backlog", True):
                self._collect_backlog(client, ep, base_dims)
            if ep.get("collect_agent", True):
                self._collect_agent(client, ep, base_dims)
        except AppWorxError as exc:
            up = 0
            logger.error("AppWorx collection failed for %s: %s", ep["displayName"], exc)
            self.report_dt_event(
                event_type="ERROR_EVENT",
                title=f"AppWorx collection failed: {ep['displayName']}",
                description=str(exc),
                properties=base_dims,
            )
        except Exception:
            up = 0
            logger.exception("Unexpected error collecting %s", ep["displayName"])
        finally:
            self.report_metric("appworx.endpoint.up", up, dimensions=base_dims)
            self.report_status(
                Status(
                    StatusValue.OK if up else StatusValue.GENERIC_ERROR,
                    f"AppWorx {ep['displayName']} {'OK' if up else 'unreachable'}",
                )
            )

    # ----- collectors -----

    def _collect_jobs(self, client: AppWorxClient, base_dims: dict[str, str]) -> None:
        jobs = client.jobs()
        active = sum(1 for j in jobs if j.get("isActive"))
        inactive = len(jobs) - active
        self.report_metric(
            "appworx.jobs.count", active, dimensions={**base_dims, "active": "true"}
        )
        self.report_metric(
            "appworx.jobs.count", inactive, dimensions={**base_dims, "active": "false"}
        )

    def _collect_process_flows(
        self, client: AppWorxClient, base_dims: dict[str, str]
    ) -> None:
        flows = client.process_flows()
        active = sum(1 for f in flows if f.get("isActive"))
        inactive = len(flows) - active
        self.report_metric(
            "appworx.process_flows.count",
            active,
            dimensions={**base_dims, "active": "true"},
        )
        self.report_metric(
            "appworx.process_flows.count",
            inactive,
            dimensions={**base_dims, "active": "false"},
        )

    def _collect_history(
        self,
        client: AppWorxClient,
        ep: dict[str, Any],
        base_dims: dict[str, str],
    ) -> None:
        finished = client.history_finished()
        failed = client.history_failed()
        self.report_metric(
            "appworx.tasks.history.completed", len(finished), dimensions=base_dims
        )
        self.report_metric(
            "appworx.tasks.history.failed", len(failed), dimensions=base_dims
        )

        if ep.get("emit_task_bizevents", True):
            for task in finished:
                self._emit_task_bizevent(ep, base_dims, task, "SUCCESS")
            for task in failed:
                self._emit_task_bizevent(ep, base_dims, task, "ERROR")
        if ep.get("emit_task_logs", False):
            for task in finished:
                self._emit_task_log(base_dims, task, "INFO", "SUCCESS")
            for task in failed:
                self._emit_task_log(base_dims, task, "ERROR", "ERROR")

    def _collect_backlog(
        self,
        client: AppWorxClient,
        ep: dict[str, Any],
        base_dims: dict[str, str],
    ) -> None:
        backlog = client.backlog()
        self.report_metric(
            "appworx.tasks.backlog.count", len(backlog), dimensions=base_dims
        )
        if ep.get("emit_task_bizevents", True):
            for task in backlog:
                self._emit_task_bizevent(ep, base_dims, task, "BACKLOG")
        if ep.get("emit_task_logs", False):
            for task in backlog:
                self._emit_task_log(base_dims, task, "WARN", "BACKLOG")

    def _collect_agent(
        self,
        client: AppWorxClient,
        ep: dict[str, Any],
        base_dims: dict[str, str],
    ) -> None:
        agent = client.agent_master()
        if not agent:
            return
        agent_dims = {**base_dims, "appworx.agent": str(agent.get("agent", "unknown"))}
        for metric_key, json_key in (
            ("appworx.agent.cpu_load", "cpuLoad"),
            ("appworx.agent.backlog_count", "backlogCount"),
            ("appworx.agent.running_count", "runningCount"),
            ("appworx.agent.scheduled_count", "scheduledProcessFlowsCount"),
            ("appworx.agent.aborted_count", "abortedCount"),
            ("appworx.agent.waiting_count", "waitingCount"),
            ("appworx.agent.on_hold_count", "onHoldCount"),
        ):
            value = agent.get(json_key)
            if value is None:
                continue
            try:
                self.report_metric(metric_key, float(value), dimensions=agent_dims)
            except (TypeError, ValueError):
                logger.debug("Skipping non-numeric %s=%r", json_key, value)

        if ep.get("emit_task_bizevents", True):
            self.report_bizevent(
                event_type="appworx.agent.status",
                payload={
                    **base_dims,
                    "appworx.agent": agent.get("agent"),
                    "state": agent.get("state"),
                    "os": agent.get("os"),
                    "nodeType": agent.get("nodeType"),
                    "statusName": agent.get("statusName"),
                    "ipAddress": agent.get("ipAddress"),
                    "cpuLoad": agent.get("cpuLoad"),
                    "backlogCount": agent.get("backlogCount"),
                    "runningCount": agent.get("runningCount"),
                    "scheduledProcessFlowsCount": agent.get(
                        "scheduledProcessFlowsCount"
                    ),
                    "abortedCount": agent.get("abortedCount"),
                    "waitingCount": agent.get("waitingCount"),
                    "onHoldCount": agent.get("onHoldCount"),
                },
            )

    # ----- emitters -----

    def _emit_task_bizevent(
        self,
        ep: dict[str, Any],
        base_dims: dict[str, str],
        task: dict[str, Any],
        status_type: str,
    ) -> None:
        run_id = task.get("runId")
        if run_id is None:
            return
        seen_key = ep["base_url"]
        seen = self._seen_run_ids.setdefault(seen_key, set())
        dedup_id = f"{status_type}:{run_id}"
        if dedup_id in seen:
            return
        if len(seen) >= MAX_SEEN_RUN_IDS:
            # crude memory cap: drop all and start fresh
            seen.clear()
        seen.add(dedup_id)

        self.report_bizevent(
            event_type=f"appworx.task.{status_type.lower()}",
            payload={
                **base_dims,
                "statusType": status_type,
                "taskName": task.get("name"),
                "runId": str(run_id),
                "applicationName": task.get("applicationName"),
                "taskStatus": task.get("statusName"),
                "dateStarted": task.get("dateStarted"),
                "dateFinished": task.get("dateFinished"),
                "virtualDay": task.get("virtualDay"),
                "requestDate": task.get("requestDate"),
            },
        )

    def _emit_task_log(
        self,
        base_dims: dict[str, str],
        task: dict[str, Any],
        severity: str,
        status_type: str,
    ) -> None:
        self.report_log_event(
            {
                "timestamp": task.get("dateFinished") or task.get("dateStarted"),
                "severity": severity,
                "content": json.dumps(
                    {
                        **base_dims,
                        "statusType": status_type,
                        "taskName": task.get("name"),
                        "runId": task.get("runId"),
                        "applicationName": task.get("applicationName"),
                        "taskStatus": task.get("statusName"),
                        "dateStarted": task.get("dateStarted"),
                        "dateFinished": task.get("dateFinished"),
                    }
                ),
            }
        )


def main():
    AppWorxExtension().run()


if __name__ == "__main__":
    main()
