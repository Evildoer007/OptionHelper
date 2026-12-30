"""Tenant-scoped immutable module-run metadata and result persistence."""

from __future__ import annotations

import ast
import hashlib
import json
import base64
import math
import re
import sys
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath
from typing import TYPE_CHECKING, Any, Callable, Iterable, Mapping, Sequence
from uuid import uuid4

_CORE_SRC = Path(__file__).resolve().parents[4] / "core" / "src"
if str(_CORE_SRC) not in sys.path:
    sys.path.insert(0, str(_CORE_SRC))

from runtime.adapters.local_store import LocalResultStore, StoreError
from runtime.protocol.models import ModuleRunRef
from runtime.research_policy import current_research_execution
from modules.reporter.selection_facts import build_host_selection_source_refs

from ..errors import AuthorizationError, ValidationError
from ..identity.session_identity import SessionIdentity
from . import _LocalDocumentStore

if TYPE_CHECKING:
    from runtime.contracts.contract_api import ResolvedContract


MODULE_RUN_REF_SCHEMA = "optionhelper.module-run-ref"


class ResultStore:
    """Stores verified module responses, never user-selected result paths."""

    def __init__(self, state: _LocalDocumentStore) -> None:
        self._state = state
        # Core owns the physical ModuleRun layout, manifest and atomic commit.
        # App owns only the tenant/principal index layered over that RunRef.
        self._core = LocalResultStore(state._root / "module-runs")
        self.reconcile_pending_module_runs()

    def commit_module_run(self, identity: SessionIdentity, task_id: str, module: str, result: dict[str, Any]) -> dict[str, str]:
        if not task_id or module not in {"payoffer", "pricer", "backtester"} or not isinstance(result, dict):
            raise ValidationError("task_id, module and result are required for a ModuleRun")
        self._require_task_owner(identity, task_id)
        run_id = _store_id(result.get("run_id") or uuid4(), "run")
        files, normalized_result = _module_run_files(identity, task_id, module, run_id, result)
        reference = self._commit_files(
            identity, task_id, module, run_id, files, normalized_result,
            defer_publication=False,
        )
        return reference

    def bind_module_store(
        self,
        identity: SessionIdentity,
        task_id: str,
        module: str,
        *,
        resolved_contract_snapshot: Mapping[str, Any],
        defer_publication: bool = False,
    ) -> "_BoundModuleResultStore":
        """Return a Core ResultStorePort scoped to one authenticated module run."""
        self._require_task_owner(identity, task_id)
        if module not in {"payoffer", "pricer", "backtester"}:
            raise ValidationError("ModuleRun module is invalid")
        if not isinstance(defer_publication, bool):
            raise ValidationError("ModuleRun publication mode is invalid")
        return _BoundModuleResultStore(
            self,
            identity,
            task_id,
            module,
            resolved_contract_snapshot,
            defer_publication,
        )

    def _commit_files(
        self,
        identity: SessionIdentity,
        task_id: str,
        module: str,
        run_id: str,
        files: dict[str, Any],
        normalized_result: dict[str, Any],
        *,
        defer_publication: bool,
        research: Mapping[str, Any] | None = None,
    ) -> dict[str, str]:
        if module not in {"payoffer", "pricer", "backtester"}:
            raise ValidationError("ModuleRun module is invalid")
        self._require_task_owner(identity, task_id)
        record_key = _module_run_key(module, run_id)
        records = self._state.read("results")
        if record_key in records:
            raise ValidationError("ModuleRun records are immutable; create a new run_id")
        try:
            predicted_ref = self._core.predict_module_run_ref(
                module=module, tenant_id=identity.tenant_id, task_id=task_id, run_id=run_id, files=files,
            )
        except StoreError as error:
            raise ValidationError(f"Core ModuleRun预提交校验失败：{error}") from error
        pending_reference = _module_run_ref_dict(predicted_ref)
        manifest = files.get("manifest.json")
        manifest = manifest if isinstance(manifest, dict) else {}
        analysis_case_id = _store_id(
            normalized_result.get("analysis_case_id") or manifest.get("analysis_case_id") or task_id,
            "case",
        )
        record = {
            **pending_reference,
            "reference_schema": MODULE_RUN_REF_SCHEMA,
            "anchor_state": "prepared",
            "created_by": identity.principal_id,
            "created_at": datetime.now(timezone.utc).isoformat(),
            "analysis_case_id": analysis_case_id,
            "status": str(normalized_result.get("status") or manifest.get("status") or "failed"),
            "result": normalized_result,
            **({"research": dict(research)} if research is not None else {}),
        }
        self._write_recovery(record_key, record)
        try:
            core_ref = self._core.commit_module_run(
                module=module, tenant_id=identity.tenant_id, task_id=task_id, run_id=run_id, files=files,
            )
        except (StoreError, FileExistsError) as error:
            self._remove_recovery(record_key)
            raise ValidationError(f"Core ModuleRun提交失败：{error}") from error
        if pending_reference != _module_run_ref_dict(core_ref):
            raise ValidationError("Core ModuleRun返回引用与预提交恢复记录不一致")
        reference = _module_run_ref_dict(core_ref)
        record.update(reference)
        record["anchor_state"] = "staged" if defer_publication else "anchored"
        self._replace_recovery(record_key, record)

        def update(value: dict[str, Any]) -> dict[str, Any]:
            if record_key in value:
                raise ValidationError("ModuleRun records are immutable; create a new run_id")
            value[record_key] = record
            return value

        try:
            self._state.update("results", update)
        except Exception as error:
            if self.reconcile_pending_module_runs() == 0:
                raise ValidationError("Core ModuleRun已提交，但App索引待恢复；下次启动将自动对账") from error
        self._remove_recovery(record_key)
        return reference

    def reconcile_pending_module_runs(self) -> int:
        """Idempotently rebuild App indices after a completed Core commit."""
        repaired = 0
        pending = self._state.read("result_recovery")
        for record_key, record in list(pending.items()):
            if not isinstance(record, dict):
                self._remove_recovery(record_key)
                continue
            try:
                current_fields = (
                    "module", "tenant_id", "task_id", "run_id", "expected_result_file_hash",
                    "expected_artifact_manifest_hash",
                )
                if record.get("reference_schema") != MODULE_RUN_REF_SCHEMA:
                    # Recovery data from another protocol is not a current
                    # RunRef and must never be reinterpreted as one.
                    self._remove_recovery(record_key)
                    continue
                if record.get("anchor_state") not in {"prepared", "staged", "anchored"}:
                    self._remove_recovery(record_key)
                    continue
                ref = ModuleRunRef(**{key: record[key] for key in current_fields})
                self._core.verify_module_run(ref, tenant_id=ref.tenant_id)
            except (KeyError, TypeError, ValueError, StoreError, FileNotFoundError, PermissionError):
                self._remove_recovery(record_key)
                continue

            def update(value: dict[str, Any]) -> dict[str, Any]:
                existing = value.get(record_key)
                if existing is not None and existing != record:
                    raise ValidationError("App ModuleRun索引与恢复记录冲突")
                value[record_key] = record
                return value

            try:
                self._state.update("results", update)
            except Exception:
                continue
            self._remove_recovery(record_key)
            repaired += 1
        return repaired

    def publish_module_run(
        self, identity: SessionIdentity, reference: ModuleRunRef | Mapping[str, str],
    ) -> None:
        """Make one verified staged run visible after its contract CAS succeeds."""

        payload = _module_run_ref_dict(reference) if isinstance(reference, ModuleRunRef) else dict(reference)
        ref = self._owned_module_run_ref(identity, payload, self._point_module_records(payload))
        try:
            self._core.verify_module_run(ref, tenant_id=identity.tenant_id)
        except (StoreError, FileNotFoundError, PermissionError) as error:
            raise ValidationError(f"Core ModuleRun不可发布：{error}") from error
        record_key = _module_run_key(ref.module, ref.run_id)

        def update(value: dict[str, Any]) -> dict[str, Any]:
            record = value.get(record_key)
            if not isinstance(record, dict) or record.get("anchor_state") != "staged":
                raise ValidationError("ModuleRun不处于待发布状态")
            record["anchor_state"] = "anchored"
            return value

        self._state.update("results", update)

    def _write_recovery(self, key: str, record: dict[str, Any]) -> None:
        def update(value: dict[str, Any]) -> dict[str, Any]:
            if key in value:
                raise ValidationError("ModuleRun恢复记录已存在")
            value[key] = record
            return value
        self._state.update("result_recovery", update)

    def _replace_recovery(self, key: str, record: dict[str, Any]) -> None:
        def update(value: dict[str, Any]) -> dict[str, Any]:
            if key not in value:
                raise ValidationError("ModuleRun恢复记录不存在")
            value[key] = record
            return value
        self._state.update("result_recovery", update)

    def _remove_recovery(self, key: str) -> None:
        def update(value: dict[str, Any]) -> dict[str, Any]:
            value.pop(key, None)
            return value
        self._state.update("result_recovery", update)

    def verify_owned_module_run(self, identity: SessionIdentity, reference: dict[str, str]) -> None:
        """Re-authorize and verify one immutable Core run without exposing its path."""

        ref = self._owned_module_run_ref(identity, reference, self._point_module_records(reference))
        try:
            self._core.verify_module_run(ref, tenant_id=identity.tenant_id)
        except (StoreError, FileNotFoundError, PermissionError) as error:
            raise ValidationError(f"Core ModuleRun不可用：{error}") from error

    def resolve_owned_module_run(self, identity: SessionIdentity, reference: dict[str, str]) -> None:
        """Current Agent dispatcher verification hook; intentionally returns no path."""

        self.verify_owned_module_run(identity, reference)

    def verify_owned_module_runs(
        self,
        requests: Iterable[tuple[SessionIdentity, dict[str, str]]],
    ) -> None:
        """Verify a bounded group of stored runs against one result-index snapshot.

        Startup recovery may need to validate every succeeded calculation job.
        Reading the immutable proof index once avoids reparsing the complete JSON
        document for each job while preserving the per-run Core file checks.
        The snapshot is local to this call and is never retained as a cache.
        """

        pending = tuple(requests)
        if not pending:
            return
        records = self._state.read_without_fields("results", ("result", "research"))
        for identity, reference in pending:
            ref = self._owned_module_run_ref(identity, reference, records)
            try:
                self._core.verify_module_run(ref, tenant_id=identity.tenant_id)
            except (StoreError, FileNotFoundError, PermissionError) as error:
                raise ValidationError(f"Core ModuleRun不可用：{error}") from error

    def _point_module_records(self, reference: Mapping[str, Any]) -> dict[str, Any]:
        """Keep the existing ownership/hash guards around one index record."""
        key = _module_run_key(reference.get("module"), reference.get("run_id"))
        record = self._state.read_record("results", key)
        return {key: record} if record is not None else {}

    def _owned_module_run_ref(
        self,
        identity: SessionIdentity,
        reference: dict[str, str],
        records: dict[str, Any],
    ) -> ModuleRunRef:
        self._resolve_module_run(identity, reference, records)
        return ModuleRunRef(
            module=str(reference["module"]), tenant_id=str(reference["tenant_id"]), task_id=str(reference["task_id"]), run_id=str(reference["run_id"]),
            expected_result_file_hash=str(reference["expected_result_file_hash"]),
            expected_artifact_manifest_hash=str(reference["expected_artifact_manifest_hash"]),
        )

    def read_owned_module_run_file(self, identity: SessionIdentity, reference: dict[str, str], name: str) -> bytes:
        ref = self._owned_module_run_ref(identity, reference, self._point_module_records(reference))
        try:
            return self._core.read_module_run_file(ref, name, tenant_id=identity.tenant_id)
        except (StoreError, FileNotFoundError, PermissionError) as error:
            raise ValidationError(f"Core ModuleRun不可读取：{error}") from error

    def read_payoff_image(self, identity: SessionIdentity, task_id: str, run_id: str) -> bytes:
        """Read only the published task-owned Payoffer SVG, verified by Core."""
        self._require_task_owner(identity, task_id)
        record = self._state.read_record("results", _module_run_key("payoffer", run_id))
        if not isinstance(record, dict) or record.get("task_id") != task_id:
            raise KeyError(run_id)
        if record.get("anchor_state") != "anchored" or record.get("status") != "succeeded":
            raise ValidationError("损益图尚未完成，无法交付")
        reference = {key: record[key] for key in (
            "module", "tenant_id", "task_id", "run_id",
            "expected_result_file_hash", "expected_artifact_manifest_hash")}
        return self.read_owned_module_run_file(identity, reference, "artifacts/payoff.svg")

    def read_owned_module_run_bundle(self, identity: SessionIdentity, reference: dict[str, str]) -> dict[str, bytes]:
        ref = self._owned_module_run_ref(identity, reference, self._point_module_records(reference))
        try:
            return self._core.read_module_run_bundle(ref, tenant_id=identity.tenant_id)
        except (StoreError, FileNotFoundError, PermissionError) as error:
            raise ValidationError(f"Core ModuleRun不可读取：{error}") from error

    def resolve_module_run(self, identity: SessionIdentity, reference: dict[str, str]) -> dict[str, Any]:
        record = self._resolve_module_run(identity, reference, self._point_module_records(reference))
        try:
            semantic_name = "result.json" if record.get("status") in {"succeeded", "partial"} else "error.json"
            semantic_value = json.loads(self.read_owned_module_run_file(identity, reference, semantic_name))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError) as error:
            raise ValidationError("Core ModuleRun缺少可验证语义结果") from error
        if not isinstance(semantic_value, dict):
            raise ValidationError("Core ModuleRun语义结果无效")
        return {**record, "result": semantic_value}

    def _resolve_module_run(
        self,
        identity: SessionIdentity,
        reference: dict[str, str],
        records: dict[str, Any],
    ) -> dict[str, Any]:
        run_id = reference.get("run_id")
        record = _stored_module_run(records, reference.get("module"), run_id)
        if not isinstance(record, dict):
            raise KeyError(str(run_id))
        if record.get("tenant_id") != identity.tenant_id:
            raise AuthorizationError("result.read", "module result belongs to another tenant")
        if record.get("task_id") != reference.get("task_id") or record.get("created_by") != identity.principal_id:
            raise AuthorizationError("result.read", "module result is not owned by current caller")
        if record.get("module") != reference.get("module"):
            raise ValidationError("ModuleRunRef module does not match stored result")
        expected = reference.get("expected_result_file_hash")
        if expected != record.get("expected_result_file_hash"):
            raise ValidationError("ModuleRunRef semantic hash does not match stored result")
        if reference.get("expected_artifact_manifest_hash") != record.get("expected_artifact_manifest_hash"):
            raise ValidationError("ModuleRunRef artifact manifest hash does not match stored result")
        return record

    def verified_fact_summary(
        self,
        identity: SessionIdentity,
        reference: dict[str, str],
        *,
        expected_binding: Mapping[str, Any] | None = None,
        expected_contract_terms: Mapping[str, Any] | None = None,
        expected_underlyings: Sequence[str] | None = None,
        research_context: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Project selected numerical facts from one still-verifiable ModuleRun.

        This is intentionally a presentation projection, not a second pricer
        or backtester.  The Core commit marker and file integrity proof are resolved
        before the App reads the immutable indexed result.  Neither tenant,
        principal, paths, raw payloads nor arbitrary fields leave this method.
        """
        record = self.resolve_module_run(identity, reference)
        try:
            result_bytes = self.read_owned_module_run_file(identity, reference, "result.json")
            result = json.loads(result_bytes)
        except (OSError, UnicodeDecodeError, json.JSONDecodeError) as error:
            raise ValidationError("已验证ModuleRun缺少可读取结果") from error
        if (
            not isinstance(result, dict)
            or hashlib.sha256(result_bytes).hexdigest() != record.get("expected_result_file_hash")
        ):
            raise ValidationError("ModuleRun结果文件哈希不匹配")
        expected = dict(expected_binding or {})
        allowed_expected = {
            "analysis_case_id", "candidate_id", "product_id", "rule_revision",
        }
        if set(expected).difference(allowed_expected):
            raise ValidationError("ModuleRun事实绑定包含未知字段")
        for field, value in expected.items():
            valid = (
                isinstance(value, int) and not isinstance(value, bool) and value > 0
                if field == "rule_revision"
                else isinstance(value, str) and bool(value)
            )
            if not valid:
                raise ValidationError(f"ModuleRun预期绑定{field}无效")
            actual = record.get("analysis_case_id") if field == "analysis_case_id" else result.get(field)
            if actual != value:
                raise ValidationError(f"ModuleRun事实与预期{field}不一致")
        run_ref = {
            "module": str(record["module"]),
            "run_id": str(record["run_id"]),
            "result_file_hash": str(record["expected_result_file_hash"]),
        }
        facts = [
            {
                **fact,
                "module": run_ref["module"],
            }
            for fact in _result_facts(str(record["module"]), result, run_ref["result_file_hash"])
        ]
        from runtime.contracts.contract_api import ResolvedContract

        try:
            snapshot = json.loads(self.read_owned_module_run_file(identity, reference, "resolved_contract.json"))
            contract = ResolvedContract.from_controlled_snapshot(snapshot)
        except (UnicodeDecodeError, ValueError, TypeError) as error:
            raise ValidationError("ModuleRun缺少可验证合同条款快照") from error
        # Candidate identifiers remain stable when its terms change. Verify the
        # frozen contract itself before projecting facts into the current round.
        frozen_contract = contract.to_dict()
        if expected_contract_terms is not None:
            if not isinstance(expected_contract_terms, Mapping) or not expected_contract_terms:
                raise ValidationError("ModuleRun预期合同条款无效")
            if frozen_contract["terms"] != dict(expected_contract_terms):
                raise ValidationError("ModuleRun合同条款与当前候选不一致，请重新计算")
        if expected_underlyings is not None:
            if (
                isinstance(expected_underlyings, (str, bytes))
                or not isinstance(expected_underlyings, Sequence)
                or not expected_underlyings
                or any(not isinstance(item, str) or not item.strip() for item in expected_underlyings)
            ):
                raise ValidationError("ModuleRun预期标的无效")
            if frozen_contract["identity"]["underlyings"] != list(expected_underlyings):
                raise ValidationError("ModuleRun标的与当前候选不一致，请重新计算")
        from runtime.contracts.research_facts import contract_research_facts
        return {
            "research_facts": contract_research_facts(contract, research_context),
            "run_ref": run_ref,
            "facts": facts,
            **({"calculation_context": _pricing_calculation_context(result)} if record["module"] == "pricer" else {}),
            **({"payoff_summary": _verified_payoff_summary(result, run_ref["result_file_hash"])}
               if record["module"] == "payoffer" else {}),
            "contract_term_facts": _contract_premium_facts(contract, reference["expected_artifact_manifest_hash"])
                + _contract_risk_facts(contract, reference["expected_artifact_manifest_hash"]),
        }

    def list_report_sources(self, *, tenant_id: str, task_id: str | None = None, query: str | None = None, source_id: str | None = None) -> dict[str, Any]:
        """Return a tenant-scoped projection of completed calculation runs.

        This is the only App-side enumeration path.  It deliberately exposes
        RunRefs and display facts only: never document-store keys, directories
        or raw result payloads.
        """
        if not tenant_id:
            raise ValidationError("tenant_id is required")
        if task_id is not None and not task_id:
            raise ValidationError("task_id is invalid")
        catalog, _ = self._list_report_sources_from_records(
            self._state.read("results"), tenant_id=tenant_id, task_id=task_id, query=query, selected_source_id=source_id,
        )
        return catalog

    def _list_report_sources_from_records(
        self,
        records: Mapping[str, Any],
        *,
        tenant_id: str,
        task_id: str | None,
        query: str | None,
        selected_source_id: str | None = None,
        created_by: str | None = None,
    ) -> tuple[dict[str, Any], dict[tuple[str, ...], dict[str, Any]]]:
        """Build one request-scoped catalog and retain its verified evidence."""

        needle = (query or "").strip().lower()
        grouped: dict[str, dict[str, Any]] = {}
        evidence: dict[tuple[str, ...], dict[str, Any]] = {}
        diagnostics: dict[str, int] = {}
        for record in records.values():
            if (
                not isinstance(record, dict)
                or record.get("tenant_id") != tenant_id
                or record.get("anchor_state") != "anchored"
            ):
                continue
            if record.get("research") and not record.get("research_selected", False):
                continue
            if created_by is not None and record.get("created_by") != created_by:
                continue
            if record.get("module") not in {"payoffer", "pricer", "backtester"} or not _completed(record.get("result")):
                continue
            if task_id is not None and record.get("task_id") != task_id:
                continue
            # Match the opaque source against committed record metadata before
            # expensive Core reads. This selects work; it never authorizes it.
            # Matching records still pass every existing integrity/owner check.
            if selected_source_id is not None and _source_id(tenant_id, str(record.get("task_id", "")),
                                                     str(record.get("analysis_case_id", ""))) != selected_source_id:
                continue
            verified_run = self._verified_report_record(record, tenant_id)
            if verified_run is None:
                diagnostics["integrity_verification_failed"] = diagnostics.get("integrity_verification_failed", 0) + 1
                continue
            try:
                verified_manifest, verified_contract, verified_result = verified_run
                candidate = _report_candidate({**record, "result": verified_result}, verified_contract)
            except ValidationError:
                # Reporter只能消费带有完整当前合同快照的正式结果。
                diagnostics["contract_projection_invalid"] = diagnostics.get("contract_projection_invalid", 0) + 1
                continue
            if needle and needle not in json.dumps(candidate, ensure_ascii=False, sort_keys=True).lower():
                continue
            source_id = _source_id(
                tenant_id,
                str(record["task_id"]),
                candidate["analysis_case_id"],
            )
            source = grouped.setdefault(source_id, {
                "source_id": source_id,
                "label": f"{candidate['product_name']} · {record['task_id']}",
                "tenant_id": tenant_id,
                "task_id": record["task_id"],
                "analysis_case_id": candidate["analysis_case_id"],
                "candidates": {},
            })
            # A candidate can have more than one saved contract snapshot:
            # for example after changing a strike and rerunning Pricing only.
            # Keep every verified run option on the same candidate; the
            # selected ModuleRunRef remains the authoritative snapshot and
            # Reporter checks compatibility before it renders a delivery.
            candidate_key = (candidate["candidate_id"], candidate["product_id"], candidate["rule_revision"])
            row = source["candidates"].setdefault(candidate_key, candidate)
            display_module = _report_module(str(record["module"]))
            reference = {
                "module": record["module"], "tenant_id": record["tenant_id"], "task_id": record["task_id"], "run_id": record["run_id"],
                "expected_result_file_hash": record["expected_result_file_hash"],
                "expected_artifact_manifest_hash": record["expected_artifact_manifest_hash"],
            }
            options = row.setdefault("module_run_options", {}).setdefault(display_module, [])
            if not any(existing == reference for existing in options):
                options.append(reference)
            evidence[_report_evidence_key(reference)] = {
                "manifest": verified_manifest,
                "resolved_contract": verified_contract,
                "saved_created_at": record.get("created_at"),
            }
        sources: list[dict[str, Any]] = []
        for grouped_source in grouped.values():
            candidates = []
            for candidate in grouped_source["candidates"].values():
                normalized = dict(candidate)
                if sum(row["candidate_id"] == candidate["candidate_id"]
                       for row in grouped_source["candidates"].values()) > 1:
                    # Old recommendations reused ids between product families.
                    # Keep those immutable runs accessible as distinct variants.
                    normalized["source_candidate_id"] = candidate["candidate_id"]
                    identity_suffix = hashlib.sha256(
                        f"{candidate['product_id']}:{candidate['rule_revision']}".encode()
                    ).hexdigest()[:12]
                    normalized["candidate_id"] = f"{candidate['candidate_id']}-product-{identity_suffix}"
                options_by_module = normalized.get("module_run_options", {})
                if not isinstance(options_by_module, dict):
                    options_by_module = {}
                normalized["module_run_options"] = {
                    module: sorted(
                        options,
                        key=lambda ref: (
                            str(ref.get("run_id", "")),
                            str(ref.get("expected_result_file_hash", "")),
                        ),
                    )
                    for module, options in options_by_module.items()
                    if isinstance(options, list) and options
                }
                # 只有唯一已验证运行可以作为默认选择；多个重试运行必须
                # 由受控selection显式绑定，绝不以字典遍历顺序决定。
                normalized["module_run_refs"] = {
                    module: options[0]
                    for module, options in normalized["module_run_options"].items()
                    if len(options) == 1
                }
                candidates.append(normalized)
            source = {**grouped_source, "candidates": candidates}
            source["source_refs"] = build_host_selection_source_refs(source, tenant_id)
            sources.append(source)
        return ({
            "tenant_id": tenant_id,
            "sources": sources,
            "source_diagnostics": {
                "excluded_run_count": sum(diagnostics.values()),
                "failure_codes": diagnostics,
            },
        }, evidence)

    def _verified_report_record(
        self,
        record: dict[str, Any],
        tenant_id: str,
    ) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any]] | None:
        """Only enumerate calculation runs whose Core commit remains intact."""
        try:
            reference = ModuleRunRef(
                module=str(record["module"]),
                tenant_id=str(record["tenant_id"]),
                task_id=str(record["task_id"]),
                run_id=str(record["run_id"]),
                expected_result_file_hash=str(record["expected_result_file_hash"]),
                expected_artifact_manifest_hash=str(record["expected_artifact_manifest_hash"]),
            )
            files = self._core.read_module_run_files(
                reference,
                ("manifest.json", "resolved_contract.json", "result.json"),
                tenant_id=tenant_id,
            )
            manifest = json.loads(files["manifest.json"])
            contract = json.loads(files["resolved_contract.json"])
            result = json.loads(files["result.json"])
            return (
                (manifest, contract, result)
                if isinstance(manifest, dict) and isinstance(contract, dict) and isinstance(result, dict)
                else None
            )
        except (KeyError, TypeError, ValueError, StoreError, FileNotFoundError, PermissionError, UnicodeDecodeError, json.JSONDecodeError):
            return None

    def select_research_results(self, identity: SessionIdentity, task_id: str, candidates) -> None:
        """Promote only explicitly selected, still-matching recommendation evidence.

        Core financial files remain immutable. Selection is an App index fact.
        """
        self._require_task_owner(identity,task_id)
        records=self._state.read("results")
        selected=[]
        for candidate in candidates:
            for reference in candidate.get("module_run_refs",[]):
                owned=self._owned_module_run_ref(identity,reference,records)
                if owned.task_id!=task_id:raise ValidationError("研究选择不属于当前任务")
                key=_module_run_key(owned.module,owned.run_id)
                research=records[key].get("research")
                if not research:continue
                snapshot=research.get("candidate_snapshot",{})
                for field in ("candidate_id","product_id","rule_revision","underlyings"):
                    if snapshot.get(field)!=candidate.get(field):raise ValidationError("研究结果不属于所选候选")
                expected=candidate.get("current_inputs",{})
                actual=snapshot.get("current_inputs",{})
                for field in ("term_overrides","module_inputs","confirmed_constraints"):
                    if actual.get(field,{})!=expected.get(field,{}):raise ValidationError("研究输入已改变，不能采用旧证据")
                self.verify_owned_module_run(identity,reference)
                selected.append(key)
        def update(value):
            for key in selected:value[key]["research_selected"]=True
            return value
        self._state.update("results",update)

    def list_owned_report_sources(self, identity: SessionIdentity, *, task_id: str | None = None, query: str | None = None) -> dict[str, Any]:
        catalog, _ = self.list_owned_report_sources_with_evidence(identity, task_id=task_id, query=query)
        return catalog

    def list_owned_report_sources_with_evidence(
        self,
        identity: SessionIdentity,
        *,
        task_id: str | None = None,
        query: str | None = None,
        source_id: str | None = None,
    ) -> tuple[dict[str, Any], dict[tuple[str, ...], dict[str, Any]]]:
        """Return owned sources and their request-local verified manifests."""

        if task_id is not None:
            self._require_task_owner(identity, task_id)
        records = self._state.read("results")
        catalog, evidence = self._list_report_sources_from_records(
            records,
            tenant_id=identity.tenant_id,
            task_id=task_id,
            query=query,
            created_by=identity.principal_id,
            selected_source_id=source_id,
        )
        owned = []
        owned_evidence_keys: set[tuple[str, ...]] = set()
        for source in catalog["sources"]:
            refs = [
                ref
                for candidate in source["candidates"]
                for options in candidate.get("module_run_options", {}).values()
                for ref in options
            ]
            if refs and all(self._owned_run(identity, ref, records=records) for ref in refs):
                owned.append(source)
                owned_evidence_keys.update(_report_evidence_key(ref) for ref in refs)
        return (
            {**catalog, "tenant_id": identity.tenant_id, "sources": owned},
            {key: value for key, value in evidence.items() if key in owned_evidence_keys},
        )

    def get_report_source(self, *, tenant_id: str, source_id: str) -> dict[str, Any]:
        if not isinstance(source_id, str) or not source_id.startswith("source_"):
            raise KeyError(source_id)
        for source in self.list_report_sources(tenant_id=tenant_id, source_id=source_id)["sources"]:
            if source["source_id"] == source_id:
                return source
        raise KeyError(source_id)

    def get_owned_report_source(self, identity: SessionIdentity, source_id: str) -> dict[str, Any]:
        catalog, _ = self.list_owned_report_sources_with_evidence(identity, source_id=source_id)
        for source in catalog["sources"]:
            if source["source_id"] == source_id:
                return source
        raise KeyError(source_id)


    def select_report_source(self, identity: SessionIdentity, task_id: str, source_id: str) -> dict[str, Any]:
        """Resolve a report source by opaque id and re-authorize it server-side."""
        source = self.get_report_source(tenant_id=identity.tenant_id, source_id=source_id)
        if source["task_id"] != task_id:
            raise AuthorizationError("result.select", "report source is not part of this task")
        self._require_task_owner(identity, task_id)
        return source

    def commit_report_run(
        self,
        identity: SessionIdentity,
        task_id: str,
        report_request: dict[str, Any],
        artifacts: list[dict[str, Any]],
        *,
        status: str = "succeeded",
    ) -> dict[str, str]:
        """Commit an immutable ReportRun and its manifest-declared bytes.

        The App never accepts a filesystem path.  HTML/PDF bytes are held under
        the App's private state store and can later be read only by their exact
        manifest name and only after tenant/principal authorization.
        """
        self._require_task_owner(identity, task_id)
        if not isinstance(report_request, dict) or not isinstance(artifacts, list) or not artifacts:
            raise ValidationError("report_request and at least one artifact are required for a ReportRun")
        if status not in {"succeeded", "partial"}:
            raise ValidationError("ReportRun status must be succeeded or partial")
        report_run_id = str(report_request.get("report_run_id") or uuid4())
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,127}", report_run_id):
            raise ValidationError("report_run_id is invalid")
        normalized = [_artifact_record(item) for item in artifacts]
        if len(normalized) > 64 or sum(int(item["size"]) for item in normalized) > 32 * 1024 * 1024:
            raise ValidationError("ReportRun portable artifact bundle exceeds the App limit")
        names = [item["name"] for item in normalized]
        if len(set(names)) != len(names):
            raise ValidationError("ReportRun artifact names must be unique")
        manifest = [{key: item[key] for key in ("name", "content_type", "sha256", "size")} for item in normalized]
        artifact_manifest_hash = _sha256(manifest)
        report_file_hash = _sha256(report_request)
        reference = {
            "tenant_id": identity.tenant_id,
            "task_id": task_id,
            "report_run_id": report_run_id,
            "expected_report_file_hash": report_file_hash,
            "expected_artifact_manifest_hash": artifact_manifest_hash,
        }
        record = {
            **reference,
            "status": status,
            "created_by": identity.principal_id,
            "created_at": datetime.now(timezone.utc).isoformat(),
            "access_scope": {"audience": identity.audience, "roles": [identity.role.value]},
            "report_request": report_request,
            "artifact_manifest": manifest,
            "artifacts": normalized,
        }
        _validate_report_record(record, report_run_id)

        def update(value: dict[str, Any]) -> dict[str, Any]:
            if report_run_id in value:
                raise ValidationError("ReportRun records are immutable; create a new report_run_id")
            value[report_run_id] = record
            return value

        self._state.update("reports", update)
        return reference

    def list_report_runs(self, identity: SessionIdentity, task_id: str) -> list[dict[str, Any]]:
        self._require_task_owner(identity, task_id)
        return self._list_report_rows(identity, self._state.read_task_reports(task_id))

    def list_report_library(self, identity: SessionIdentity) -> list[dict[str, Any]]:
        task_titles = {
            task_id: str(task.get("subject") or "未命名任务")
            for task_id, task in self._state.read("tasks").items()
            if isinstance(task, dict)
            and task.get("tenant_id") == identity.tenant_id
            and task.get("created_by") == identity.principal_id
        }
        reports = self._state.read_reports_for_tasks(tuple(task_titles))
        return [
            {**row, "task_subject": task_titles[row["task_id"]]}
            for row in self._list_report_rows(identity, reports)
            if row["artifacts"]
        ]

    def _list_report_rows(self, identity: SessionIdentity, reports: dict[str, Any]) -> list[dict[str, Any]]:
        rows = []
        documents = self._state.read_report_edit_metadata(tuple(reports))
        for report_run_id, record in reports.items():
            if not isinstance(record, dict) or record.get("tenant_id") != identity.tenant_id:
                continue
            if record.get("created_by") != identity.principal_id or not _report_visible(identity, record):
                continue
            _validate_report_record(record, report_run_id)
            row = _report_projection(record)
            document = documents.get(report_run_id)
            if isinstance(document, dict):
                self._authorize_report(identity, record)
                row.update(title=document["title"], updated_at=document["updated_at"], manual_edit=True)
                # Keep frozen supplementary deliveries when the primary document is edited.
                public = (record.get("report_request", {}).get("reporter_audit", {})
                          .get("public_delivery", {}))
                supplements = {item.get("artifact_name") for item in public.get("deliveries", [])
                               if isinstance(item, dict) and item.get("role") == "supplement"}
                supplements.add("position-amounts.html")
                original_supplements = [{**item, "role": "supplement", "frozen_source": True,
                    "display_name": "名义规模金额附表（原始交付）" if item["name"] == "position-amounts.html"
                                    else item.get("display_name", item["name"]),
                    "url": f"/api/reports/{report_run_id}/artifacts/{item['name']}"}
                    for item in row["artifacts"] if item["name"] in supplements]
                row["artifacts"] = [{"name": item["name"], "content_type": item["content_type"],
                    "display_name": document["title"] + PurePosixPath(item["name"]).suffix,
                    "url": f"/api/reports/{report_run_id}/document-artifacts/{item['name']}"}
                    for item in document["artifacts"] if not item["name"].startswith("assets/")]
                row["artifacts"].extend(original_supplements)
            rows.append(row)
        return sorted(rows, key=lambda item: item["created_at"], reverse=True)

    def get_report_document(self, identity: SessionIdentity, report_run_id: str) -> dict[str, Any] | None:
        """The original delivery authorizes its independently editable working document."""
        self._owned_report_record(identity, report_run_id)
        return self._state.read_record("report_documents", report_run_id)

    def save_report_document(self, identity: SessionIdentity, report_run_id: str,
                             document: dict[str, Any], artifacts: list[dict[str, Any]], *,
                             edit_request_id: str | None = None,
                             edit_request_hash: str | None = None) -> dict[str, Any]:
        source = self._owned_report_record(identity, report_run_id)
        encoded = [{"name": _report_artifact_name(item["name"]), "content_type": item["content_type"],
                    "content": base64.b64encode(item["content"]).decode("ascii")} for item in artifacts]
        saved = {}
        def update(records):
            previous = records.get(report_run_id, {})
            requests = dict(previous.get("edit_requests", {}))
            document_hash = _sha256(document)
            if edit_request_id is not None:
                if not isinstance(edit_request_id, str) or not re.fullmatch(r"[0-9a-f]{32}", edit_request_id):
                    raise ValidationError("edit_request_id无效")
                if not isinstance(edit_request_hash, str) or not re.fullmatch(r"[0-9a-f]{64}", edit_request_hash):
                    raise ValidationError("编辑请求缺少内容摘要")
                replay = requests.get(edit_request_id)
                if replay is not None:
                    if replay["request_hash"] != edit_request_hash:
                        raise ValidationError("保存请求编号已用于不同内容，请重新保存")
                    current_hash = _sha256({key: previous.get(key) for key in ("title", "html", "chart_specs")})
                    if replay["document_hash"] != current_hash:
                        raise ValidationError("报告已有更新内容，旧保存请求不能覆盖，请刷新报告")
                    saved.update(previous)
                    return
                requests[edit_request_id] = {"request_hash": edit_request_hash, "document_hash": document_hash}
            unchanged = all(previous.get(key) == document.get(key) for key in ("title", "html", "chart_specs"))
            # A changed draft invalidates older exports. Same-content exports share one document.
            merged = {item["name"]: item for item in previous.get("artifacts", [])} if unchanged else {}
            merged.update({item["name"]: item for item in encoded})
            saved.update(document, task_id=source["task_id"], tenant_id=identity.tenant_id,
                         created_by=identity.principal_id, artifacts=list(merged.values()),
                         updated_at=datetime.now(timezone.utc).isoformat())
            if requests:
                saved["edit_requests"] = requests
            records[report_run_id] = saved
        self._state.update("report_documents", update)
        return saved

    def read_report_document_artifact(self, identity: SessionIdentity, report_run_id: str,
                                      artifact_name: str) -> tuple[bytes, str]:
        document = self.get_report_document(identity, report_run_id)
        return self._report_artifact_from_record(document, artifact_name, editable=True)

    def report_delivery(self, identity: SessionIdentity, report_run_id: str, *,
                        editable: bool = False) -> tuple[str, Callable[[str], tuple[bytes, str]]]:
        """Bind all reads for one delivery to the same authorized snapshot."""
        if editable:
            record = self.get_report_document(identity, report_run_id)
            if record is None:
                raise KeyError(report_run_id)
            title = record["title"]
        else:
            record = self._owned_report_record(identity, report_run_id)
            title = ""

        def read_asset(name: str) -> tuple[bytes, str]:
            return self._report_artifact_from_record(record, name, editable=editable)

        return title, read_asset

    @staticmethod
    def _report_artifact_from_record(record: Mapping[str, Any] | None, artifact_name: str, *,
                                     editable: bool = False) -> tuple[bytes, str]:
        """Read an artifact from an already authorized, request-local snapshot."""
        artifact_name = _report_artifact_name(artifact_name)
        for item in (record or {}).get("artifacts", []):
            if item["name"] == artifact_name:
                content = base64.b64decode(item["content"], validate=True) if editable else _decode_report_artifact(item)
                return content, item["content_type"]
        raise KeyError(artifact_name)

    def resolve_report_run(self, identity: SessionIdentity, reference: dict[str, str]) -> dict[str, Any]:
        if not isinstance(reference, dict):
            raise ValidationError("ReportRunRef must be an object")
        report_run_id = reference.get("report_run_id")
        record = self.get_owned_report_run(identity, report_run_id)
        if any(reference.get(field) != record.get(field) for field in ("tenant_id", "task_id")):
            raise ValidationError("ReportRunRef scope does not match stored report")
        if reference.get("expected_report_file_hash") != record.get("expected_report_file_hash"):
            raise ValidationError("ReportRunRef semantic fact hash does not match stored report")
        if reference.get("expected_artifact_manifest_hash") != record.get("expected_artifact_manifest_hash"):
            raise ValidationError("ReportRunRef artifact manifest hash does not match stored report")
        return record

    def get_owned_report_run(self, identity: SessionIdentity, report_run_id: str) -> dict[str, Any]:
        """Read one immutable delivery for a fact-preserving re-render."""

        record = self._owned_report_record(identity, report_run_id)
        for artifact in record["artifacts"]:
            _decode_report_artifact(artifact)
        return record

    def _owned_report_record(self, identity: SessionIdentity, report_run_id: str) -> dict[str, Any]:
        if not isinstance(report_run_id, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,127}", report_run_id):
            raise ValidationError("report_run_id is invalid")
        record = self._state.read_record("reports", report_run_id)
        if not isinstance(record, dict):
            raise KeyError(report_run_id)
        self._authorize_report(identity, record)
        if not isinstance(record.get("task_id"), str):
            raise ValidationError("ReportRun task identity is invalid")
        self._require_task_owner(identity, record["task_id"])
        _validate_report_record(record, report_run_id)
        return record

    def read_report_artifact(self, identity: SessionIdentity, report_run_id: str, artifact_name: str) -> tuple[bytes, str]:
        return self._report_artifact_from_record(self._owned_report_record(identity, report_run_id), artifact_name)

    def _require_task_owner(self, identity: SessionIdentity, task_id: str) -> None:
        records = self._state.read("tasks")
        task = records.get(task_id)
        if not isinstance(task, dict) or task.get("tenant_id") != identity.tenant_id or task.get("created_by") != identity.principal_id:
            raise AuthorizationError("result.read", "task is not owned by current caller")

    def _owned_run(
        self,
        identity: SessionIdentity,
        reference: dict[str, Any],
        *,
        records: Mapping[str, Any] | None = None,
    ) -> bool:
        record = _stored_module_run(
            records if records is not None else self._point_module_records(reference),
            reference.get("module"), reference.get("run_id"),
        )
        return (
            isinstance(record, dict)
            and record.get("module") == reference.get("module")
            and record.get("tenant_id") == identity.tenant_id
            and record.get("created_by") == identity.principal_id
        )

    def _authorize_report(self, identity: SessionIdentity, record: dict[str, Any]) -> None:
        if record.get("tenant_id") != identity.tenant_id or record.get("created_by") != identity.principal_id:
            raise AuthorizationError("report.read", "ReportRun is not owned by current caller")
        if not _report_visible(identity, record):
            raise AuthorizationError("report.read", "ReportRun audience does not allow current role")


class _BoundModuleResultStore:
    """ResultStorePort adapter that cannot escape its authenticated task."""

    def __init__(
        self,
        owner: ResultStore,
        identity: SessionIdentity,
        task_id: str,
        module: str,
        resolved_contract_snapshot: Mapping[str, Any],
        defer_publication: bool,
    ) -> None:
        self._owner = owner
        self._identity = identity
        self._task_id = task_id
        self._module = module
        self._resolved_contract_snapshot = _validated_run_snapshot(resolved_contract_snapshot)
        self._defer_publication = defer_publication
        self._research = current_research_execution()

    def predict_module_run_ref(
        self,
        *,
        module: str,
        tenant_id: str,
        task_id: str,
        run_id: str,
        files: Mapping[str, Any],
    ) -> ModuleRunRef:
        self._require_write_scope(module, tenant_id, task_id)
        committed_files = self._complete_run_files(files)
        try:
            return self._owner._core.predict_module_run_ref(
                module=module,
                tenant_id=tenant_id,
                task_id=task_id,
                run_id=run_id,
                files=committed_files,
            )
        except (StoreError, FileNotFoundError, PermissionError) as error:
            raise ValidationError(f"Core ModuleRun无法预提交：{error}") from error

    def commit_module_run(
        self, *, module: str, tenant_id: str, task_id: str, run_id: str, files: dict[str, Any],
    ) -> ModuleRunRef:
        self._require_write_scope(module, tenant_id, task_id)
        committed_files = self._complete_run_files(files)
        raw_result = committed_files.get("result.json")
        manifest = committed_files.get("manifest.json")
        lifecycle_status = manifest.get("status") if isinstance(manifest, dict) else None
        if isinstance(raw_result, dict) and lifecycle_status in {"succeeded", "partial"}:
            # Core computes the only authoritative file hash from the exact
            # committed result.json bytes.
            committed_result = dict(raw_result)
            committed_result.pop("result_file_hash", None)
            committed_manifest = dict(manifest)
            committed_manifest.pop("result_file_hash", None)
            committed_files["result.json"] = committed_result
            committed_files["manifest.json"] = committed_manifest
            # Core's immutable manifest, rather than a page response, is the
            # terminal-state authority.  Some compute modules write a pure
            # financial result.json without status; preserve its facts and
            # project the committed status only into the App index so it can
            # be selected by Reporter after Core verification.
            analysis_case_id = _store_id(manifest.get("analysis_case_id") or task_id, "case")
            normalized_result = {
                **committed_result,
                "analysis_case_id": analysis_case_id,
                "status": lifecycle_status,
            }
        elif lifecycle_status in {"failed", "unsupported", "cancelled", "timed_out"}:
            error_result = files.get("error.json")
            if not isinstance(error_result, Mapping):
                raise ValidationError("失败ModuleRun缺少正式error.json")
            normalized_result = {
                "ok": False,
                "module": module,
                "status": lifecycle_status,
                "error": dict(error_result),
            }
        else:
            raise ValidationError("ModuleRun manifest缺少正式终态")
        reference = self._owner._commit_files(
            self._identity,
            task_id,
            module,
            _store_id(run_id, "run"),
            committed_files,
            normalized_result,
            defer_publication=self._defer_publication,
            research=self._research,
        )
        return ModuleRunRef(**reference)

    def _complete_run_files(self, files: Mapping[str, Any]) -> dict[str, Any]:
        """Attach the Host-compiled snapshot before Core predicts or commits."""

        committed = _without_retired_business_fields(dict(files))
        snapshot = dict(self._resolved_contract_snapshot)
        identity = snapshot["identity"]
        product_id = identity["product_id"]
        rule_revision = identity["rule_revision"]
        committed["resolved_contract.json"] = snapshot
        raw_result = committed.get("result.json")
        if isinstance(raw_result, Mapping):
            committed["result.json"] = {
                **dict(raw_result),
                "resolved_contract": snapshot,
                "product_id": product_id,
                "rule_revision": rule_revision,
            }
        raw_manifest = committed.get("manifest.json")
        if isinstance(raw_manifest, Mapping):
            committed["manifest.json"] = {
                **dict(raw_manifest),
                "product_id": product_id,
                "rule_revision": rule_revision,
                "resolved_contract_snapshot": "resolved_contract.json",
            }
        return committed

    def verify_module_run(self, ref: ModuleRunRef, *, tenant_id: str) -> None:
        """Verify a scoped RunRef without exposing a directory to new callers."""

        if ref.module != self._module:
            raise AuthorizationError("result.read", "ModuleRun module does not match authenticated App module")
        if tenant_id != self._identity.tenant_id or ref.task_id != self._task_id:
            raise AuthorizationError("result.read", "ModuleRun scope does not match authenticated App task")
        self._owner.verify_owned_module_run(self._identity, _module_run_ref_dict(ref))

    def read_module_run_file(self, ref: ModuleRunRef, name: str, *, tenant_id: str) -> bytes:
        if ref.module != self._module:
            raise AuthorizationError("result.read", "ModuleRun module does not match authenticated App module")
        if tenant_id != self._identity.tenant_id or ref.task_id != self._task_id:
            raise AuthorizationError("result.read", "ModuleRun scope does not match authenticated App task")
        self._owner.verify_owned_module_run(self._identity, _module_run_ref_dict(ref))
        try:
            return self._owner._core.read_module_run_file(ref, name, tenant_id=tenant_id)
        except (StoreError, FileNotFoundError, PermissionError) as error:
            raise ValidationError(f"Core ModuleRun不可读取：{error}") from error

    def read_module_run_bundle(self, ref: ModuleRunRef, *, tenant_id: str) -> dict[str, bytes]:
        if ref.module != self._module:
            raise AuthorizationError("result.read", "ModuleRun module does not match authenticated App module")
        if tenant_id != self._identity.tenant_id or ref.task_id != self._task_id:
            raise AuthorizationError("result.read", "ModuleRun scope does not match authenticated App task")
        return self._owner.read_owned_module_run_bundle(
            self._identity,
            _module_run_ref_dict(ref),
        )

    def _require_write_scope(self, module: str, tenant_id: str, task_id: str) -> None:
        if module != self._module:
            raise AuthorizationError("result.write", "ModuleRun module does not match authenticated App module")
        if tenant_id != self._identity.tenant_id or task_id != self._task_id:
            raise AuthorizationError("result.write", "ModuleRun scope does not match authenticated App task")


def _validated_run_snapshot(value: Mapping[str, Any]) -> dict[str, Any]:
    from runtime.contracts.contract_api import ResolvedContract

    try:
        snapshot = ResolvedContract.from_controlled_snapshot(value).to_controlled_snapshot()
    except (TypeError, ValueError) as error:
        raise ValidationError("ModuleRun缺少有效的当前输入ResolvedContract快照") from error
    identity = snapshot.get("identity")
    product_id = identity.get("product_id") if isinstance(identity, Mapping) else None
    revision = identity.get("rule_revision") if isinstance(identity, Mapping) else None
    if (
        not isinstance(product_id, str)
        or not product_id
        or not isinstance(revision, int)
        or isinstance(revision, bool)
        or revision <= 0
    ):
        raise ValidationError("ModuleRun快照缺少product_id或正整数rule_revision")
    return snapshot


_PRICING_FACTS = (
    ("pv_percent", "PV(%)", "percent"),
    ("standard_error_percent", "估值标准误", "percent"),
)
_GREEK_NAMES = {"delta": "Delta", "gamma": "Gamma", "vega": "Vega", "theta": "Theta", "rho": "Rho"}
_BACKTEST_FACTS = (
    ("average_contract_settlement_return", "平均合同结算收益率", "percent"),
    ("median_contract_settlement_return", "中位合同结算收益率", "percent"),
    ("minimum_contract_settlement_return", "最低合同结算收益率", "percent"),
    ("maximum_contract_settlement_return", "最高合同结算收益率", "percent"),
    ("positive_return_rate", "历史正收益样本占比", "percent"),
    ("positive_return_count", "正收益样本数", "count"),
    ("zero_return_count", "零收益样本数", "count"),
    ("negative_return_count", "负收益样本数", "count"),
)


def _result_facts(module: str, result: dict[str, Any], result_hash: str) -> list[dict[str, Any]]:
    """Select a small stable display vocabulary from a verified result."""
    source: dict[str, Any]
    selected: list[tuple[str, str, object, str | None]] = []
    if module == "pricer":
        source = result.get("pricing") if isinstance(result.get("pricing"), dict) else {}
        if source.get("result_kind") == "fair_parameter_solution":
            for key, label, unit in (("solution", "反解参数值", "percent"), ("residual", "求解残差", "percent"),
                                     ("target_value", "目标合同价值", "percent"), ("base_parameter", "反解前参数值", "percent"),
                                     ("iterations", "求解迭代次数", "count")):
                value = _number(source.get(key))
                if value is not None:
                    selected.append((f"fair_parameter.{key}", label, value, unit))
        for key, label, unit in _PRICING_FACTS:
            value = _number(source.get(key))
            if key == "standard_error_percent" and (value is None or value < 0 or source.get("path_count") in (0, 1)):
                continue
            if value is not None:
                selected.append((key, label, value, unit))
        # For long vanilla options and debit verticals at inception, the
        # future payoff PV is the fair upfront premium. Never label total NPV
        # (which includes the contractual premium) as that price. Other
        # structures/valuation dates remain unsupported rather than guessed.
        lifecycle = source.get("cashflow_lifecycle", {})
        if (str(result.get("product_id")) in {"1.1", "1.2", "2.1", "2.3"}
            and isinstance(lifecycle, dict)
            and lifecycle.get("schema") == "optionhelper.pricer-cashflow-lifecycle.v1"
            and lifecycle.get("valuation_relation") in {"at_contract_start", "implicit_contract_start"}):
            remaining = lifecycle.get("remaining_value", {})
            value = _number(remaining.get("pv_percent")) if isinstance(remaining, dict) else None
            if value is not None and value >= 0:
                selected.append(("theoretical_premium", "期初理论权利金率（非市场报价）", value, "percent"))
        greeks = source.get("greeks") if isinstance(source.get("greeks"), dict) else {}
        for raw_name, raw_value in greeks.items():
            name = str(raw_name).lower()
            if name not in _GREEK_NAMES:
                continue
            value, unit = _risk_number(raw_value)
            if value is not None:
                selected.append((f"greeks.{name}", _GREEK_NAMES[name], value, unit))
    elif module == "backtester":
        source = result.get("backtest") if isinstance(result.get("backtest"), dict) else result
        metrics = source.get("common_metrics") if isinstance(source.get("common_metrics"), dict) else source
        for key, label, unit in _BACKTEST_FACTS:
            value = _number(metrics.get(key)) if isinstance(metrics, dict) else None
            if unit == "count" and (not isinstance(value, int) or value < 0):
                continue
            if value is not None:
                selected.append((key, label, value, unit))
        minimum = _number(metrics.get("minimum_contract_settlement_return"))
        if minimum is not None:
            selected.append(("max_loss_contract_settlement_return", "历史样本最大亏损率", max(0.0, -minimum), "percent"))
    else:
        selected = []
    return [
        {
            "fact_ref": _fact_ref(result_hash, path, value),
            "metric": path,
            "label": label,
            "value": value,
            **({"source_unit": source["greeks"][path.split(".")[1]].get("pv_percent_unit") or source["greeks"][path.split(".")[1]].get("unit")}
               if module == "pricer" and path.startswith("greeks.") and isinstance(source["greeks"].get(path.split(".")[1]), dict) else {}),
            **({"unit": unit} if unit else {}),
            **({"value_encoding": "decimal_ratio"} if unit == "percent" else {}),
            **({"derived_from": "minimum_contract_settlement_return", "derivation": "max(0,-minimum_contract_settlement_return)"}
               if path == "max_loss_contract_settlement_return" else {}),
        }
        for path, label, value, unit in selected[:24]
    ]


def _pricing_calculation_context(result: Mapping[str, Any]) -> dict[str, Any]:
    """Only copy interpretation fields from the verified run; never recompute."""
    pricing = result.get("pricing", {})
    market = pricing.get("market_snapshot") or result.get("market_snapshot", {})
    snapshot = pricing.get("input_snapshot") or result.get("input_snapshot", {})
    identity = snapshot.get("contract", {}).get("identity", {})
    return {
        "method": pricing.get("method"),
        "price_convention": pricing.get("price_convention"),
        "value_basis": pricing.get("value_basis"),
        "reference_prices": dict(identity.get("reference_prices", {})),
        "market_data_used": bool((market.get("data_ref") or snapshot.get("market_data_refs") or result.get("data_refs")) and market.get("spot")),
        **({"result_kind": pricing["result_kind"], "solve_status": pricing.get("status"),
            "target_id": pricing.get("target_id"), "quote_eligible": pricing.get("quote_eligible"),
            "precision_status": pricing.get("precision_status"),
            "fair_parameter_reading": "solution是公开比例编码的反解条款值，不是普通PV。residual是求解残差；solved表示已收敛。是否可正式报价按quote_eligible说明。",
        } if pricing.get("result_kind") == "fair_parameter_solution" else {}),
        "cashflow_lifecycle": pricing.get("cashflow_lifecycle", {}),
        "cashflow_reading": "区分剩余价值、当日现金流和累计损益。期初费用属于合同现金流，"
                            "不能笼统说不影响估值；按当前估值日和已实现状态解释本次结果。",
        **{key: market[key] for key in (
            "valuation_date", "effective_valuation_session", "spot", "normalized_spot", "historical_volatility", "hv_window",
            "spot_input_source", "scenario_reference_prices", "original_reference_prices",
            "volatility", "volatility_source", "risk_free_rate", "dividend_yield", "time_to_maturity",
        ) if key in market},
        "greek_reading": "保留source_unit的原风险因子单位。per_spot是实际市场价格变动一个单位，"
                         "不能当成归一化S0=100坐标的一个点；per_spot_squared同理。"
                         "金额Greeks仅在原比例结果上乘名义规模，不改变风险因子坐标。",
    }


def _contract_premium_facts(contract: ResolvedContract, artifact_manifest_hash: str) -> list[dict[str, Any]]:
    from runtime.contracts.contract_api import bind_term_symbols, load_registry

    """Project a registered premium term only with uniform initial cashflow evidence."""
    catalog = load_registry()["term_catalog"]
    keys = [key for key in ("Pi_0", "P_net", "p") if key in contract.terms]
    if len(keys) != 1:
        return []
    key = keys[0]
    raw = _number(contract.terms[key])
    metadata = catalog.get(key, {})
    unit, symbol = metadata.get("unit"), metadata.get("symbol")
    if raw is None or raw < 0 or unit not in {"premium_percent_s0_100", "rate"} or not isinstance(symbol, str):
        return []
    if unit == "premium_percent_s0_100" and contract.terms.get("S0") != 100.0:
        return []
    bindings = bind_term_symbols(contract.terms, catalog)
    coefficients: list[float] = []
    expressions: set[str] = set()
    try:
        for path in contract.paths:
            for case in path["cases"]:
                # A term that also chooses the economic branch or a future
                # payment is not a uniform contractual initial premium.
                if any(symbol in {node.id for node in ast.walk(ast.parse(text, mode="eval")) if isinstance(node, ast.Name)}
                       for text in (path["condition"], case["domain"])):
                    return []
                calls = [node for node in ast.walk(ast.parse(case["pnl"], mode="eval"))
                         if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "cash"]
                coefficient = 0.0
                found = False
                for call in calls:
                    if len(call.args) != 2:
                        return []
                    amount = call.args[1]
                    if symbol not in {node.id for node in ast.walk(amount) if isinstance(node, ast.Name)}:
                        continue
                    time = call.args[0]
                    if not isinstance(time, ast.Constant) or isinstance(time.value, bool) or time.value != 0:
                        return []
                    expression = ast.unparse(amount)
                    constant, slope = _premium_affine_terms(amount, symbol, bindings)
                    if not math.isfinite(constant) or not math.isfinite(slope) or constant != 0.0 or slope >= 0.0:
                        return []
                    coefficient += slope
                    expressions.add(expression)
                    found = True
                if not found:
                    return []
                coefficients.append(coefficient)
    except (ValueError, TypeError, KeyError):
        return []
    if not coefficients or not all(math.isclose(value, coefficients[0], rel_tol=1e-12, abs_tol=1e-12) for value in coefficients):
        return []
    value = raw / 100.0 if unit == "premium_percent_s0_100" else raw
    cost = -coefficients[0] * raw / 100.0
    cost_ref = _fact_ref(artifact_manifest_hash, "resolved_contract.initial_premium_cost", cost)
    return [{
        "fact_ref": cost_ref,
        "metric": "initial_premium_cost", "label": "合同期初权利金支出率", "value": cost,
        "unit": "percent", "value_encoding": "decimal_ratio", "source": "contract_terms",
        "evidence": {"basis": "uniform_initial_cashflow", "cashflow_coefficient": coefficients[0],
                     "raw_premium_term": raw, "cashflow_expressions": sorted(expressions)},
    }, {
        "fact_ref": _fact_ref(artifact_manifest_hash, f"resolved_contract.terms.{key}", value),
        "metric": "premium", "label": "合同期权费率", "value": value,
        "unit": "percent", "value_encoding": "decimal_ratio", "source": "contract_terms",
        "evidence": {"term_key": key, "registered_unit": unit, "raw_value": raw,
                     "basis": "registered_premium_term", "cashflow_time": 0,
                     "cashflow_expressions": sorted(expressions)},
    }, {
        "fact_ref": _fact_ref(artifact_manifest_hash, "resolved_contract.initial_premium_cashflow", -cost),
        "metric": "initial_premium_cashflow", "label": "合同期初权利金现金流率（支出为负）",
        "value": -cost, "unit": "percent", "value_encoding": "decimal_ratio", "source": "contract_terms",
        "evidence": {"basis": "uniform_initial_cashflow", "cashflow_time": 0,
                     "cost_ref": cost_ref, "cashflow_expressions": sorted(expressions)},
    }]


def _premium_affine_terms(node: ast.AST, symbol: str, bindings: Mapping[str, Any]) -> tuple[float, float]:
    """Prove affine dependence structurally; numerical samples are not evidence."""
    if isinstance(node, ast.Name) and node.id == symbol:
        return 0.0, 1.0
    if symbol not in {item.id for item in ast.walk(node) if isinstance(item, ast.Name)}:
        from runtime.contracts.contract_api import evaluate_formula

        return float(evaluate_formula(ast.unparse(node), bindings)), 0.0
    if isinstance(node, ast.UnaryOp) and isinstance(node.op, (ast.UAdd, ast.USub)):
        constant, slope = _premium_affine_terms(node.operand, symbol, bindings)
        sign = -1 if isinstance(node.op, ast.USub) else 1
        return sign * constant, sign * slope
    if isinstance(node, ast.BinOp):
        left, right = (_premium_affine_terms(part, symbol, bindings) for part in (node.left, node.right))
        if isinstance(node.op, ast.Add):
            return left[0] + right[0], left[1] + right[1]
        if isinstance(node.op, ast.Sub):
            return left[0] - right[0], left[1] - right[1]
        if isinstance(node.op, ast.Mult) and not (left[1] and right[1]):
            return left[0] * right[0], left[0] * right[1] + left[1] * right[0]
        if isinstance(node.op, ast.Div) and right[1] == 0.0 and right[0] != 0.0:
            return left[0] / right[0], left[1] / right[0]
    raise ValueError("Premium cashflow is not provably affine")


def _number(value: object) -> int | float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(float(value)):
        return None
    return value


def _risk_number(value: object) -> tuple[int | float | None, str | None]:
    if not isinstance(value, dict):
        return None, None
    numeric = _number(value.get("pv_percent_value"))
    return (numeric, "percent") if numeric is not None else (None, None)


def _fact_ref(result_hash: str, path: str, value: object) -> str:
    payload = json.dumps({"result_hash": result_hash, "path": path, "value": value}, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return f"fact_{hashlib.sha256(payload.encode('utf-8')).hexdigest()[:24]}"


def _completed(value: object) -> bool:
    return isinstance(value, dict) and value.get("ok") is not False and value.get("status") == "succeeded"


_RETIRED_RUN_FIELDS = frozenset({
    "catalog" + "_version",
    "product" + "_version",
    "product" + "_version_content_hash",
    "contract" + "_fingerprint",
    "registry" + "_snapshot_hash",
    "product" + "_snapshot_hash",
    "product" + "_paths_hash",
    "execution" + "_fingerprint",
    "semantic" + "_result_hash",
    "business" + "_hash",
    "term_overrides" + "_fingerprint",
    "constraints" + "_fingerprint",
    "ranking_spec" + "_fingerprint",
    "candidate" + "_version_id",
    "candidate" + "_key",
    "base_contract" + "_ref",
})


def _without_retired_business_fields(value: Any) -> Any:
    """Project module output onto the current product-and-revision protocol."""

    if isinstance(value, Mapping):
        return {
            str(key): _without_retired_business_fields(item)
            for key, item in value.items()
            if str(key) not in _RETIRED_RUN_FIELDS
        }
    if isinstance(value, list):
        return [_without_retired_business_fields(item) for item in value]
    if isinstance(value, tuple):
        return tuple(_without_retired_business_fields(item) for item in value)
    return value


def _store_id(value: object, prefix: str) -> str:
    text = str(value or "")
    if re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}", text) and text not in {".", ".."}:
        return text
    return f"{prefix}-{hashlib.sha256(text.encode('utf-8')).hexdigest()[:24]}"


def _module_run_key(module: object, run_id: object) -> str:
    return f"{module}:{run_id}"


def _module_run_ref_dict(ref: ModuleRunRef) -> dict[str, str]:
    return {
        "module": ref.module,
        "tenant_id": ref.tenant_id,
        "task_id": ref.task_id,
        "run_id": ref.run_id,
        "expected_result_file_hash": ref.expected_result_file_hash,
        "expected_artifact_manifest_hash": ref.expected_artifact_manifest_hash,
    }


def _stored_module_run(records: dict[str, Any], module: object, run_id: object) -> dict[str, Any] | None:
    record = records.get(_module_run_key(module, run_id))
    return record if isinstance(record, dict) else None


def _module_run_files(
    identity: SessionIdentity, task_id: str, module: str, run_id: str, result: dict[str, Any],
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Build the one Core ModuleRun file set from an already-authorized tool result.

    The browser never supplies filenames or an output directory.  Incomplete
    failed runs still get a terminal Core manifest; only verified successful
    contracts are later eligible for Reporter selection.
    """
    safe_run_id = _store_id(run_id, "run")
    value = dict(result)
    value["run_id"] = safe_run_id
    status_raw = value.get("status")
    if status_raw not in {"succeeded", "partial", "failed", "unsupported", "cancelled", "timed_out"}:
        raise ValidationError("ModuleRun.status不是正式状态")
    status = str(status_raw)
    contract = value.get("resolved_contract")
    resolved_contract = dict(contract) if isinstance(contract, dict) else {}
    if status in {"succeeded", "partial"} and not resolved_contract:
        raise ValidationError("成功ModuleRun缺少resolved_contract")
    contract_identity = resolved_contract.get("identity")
    rule_revision = contract_identity.get("rule_revision") if isinstance(contract_identity, Mapping) else None
    if status in {"succeeded", "partial"} and (
        isinstance(rule_revision, bool) or not isinstance(rule_revision, int) or rule_revision <= 0
    ):
        raise ValidationError("成功ModuleRun的ResolvedContract缺少正整数rule_revision")
    raw_analysis_case_id = value.get("analysis_case_id")
    if status in {"succeeded", "partial"} and not isinstance(raw_analysis_case_id, str):
        raise ValidationError("成功ModuleRun缺少analysis_case_id")
    analysis_case_id = _store_id(raw_analysis_case_id, "case") if isinstance(raw_analysis_case_id, str) else ""
    raw_candidate_id = value.get("candidate_id")
    if status in {"succeeded", "partial"} and not isinstance(raw_candidate_id, str):
        raise ValidationError("成功ModuleRun缺少candidate_id")
    candidate_id = _store_id(raw_candidate_id, "candidate") if isinstance(raw_candidate_id, str) else ""
    if candidate_id:
        value["candidate_id"] = candidate_id
    value = _without_retired_business_fields(value)
    if status in {"succeeded", "partial"}:
        value["product_id"] = contract_identity["product_id"]
        value["rule_revision"] = rule_revision
    limitations = value.get("limitations")
    if not isinstance(limitations, list) or any(not isinstance(item, str) for item in limitations):
        limitations = []
    data_refs = value.get("data_refs") if isinstance(value.get("data_refs"), list) else []
    manifest: dict[str, Any] = {
        "module": module,
        "tenant_id": identity.tenant_id,
        "task_id": task_id,
        "run_id": safe_run_id,
        "analysis_case_id": analysis_case_id,
        "candidate_id": candidate_id,
        "status": status,
        "lifecycle_status": status,
        "product_id": contract_identity.get("product_id") if isinstance(contract_identity, Mapping) else None,
        "rule_revision": rule_revision,
        "input_snapshot": "input_snapshot.json",
        "resolved_contract_snapshot": "resolved_contract.json",
        "data_refs": "data_refs.json",
        "limitations": "limitations.json",
    }
    files: dict[str, Any] = {
        "input_snapshot.json": {"module": module, "task_id": task_id, "analysis_case_id": analysis_case_id},
        "resolved_contract.json": resolved_contract,
        "data_refs.json": json.dumps(data_refs, ensure_ascii=False, sort_keys=True, separators=(",", ":")),
        "limitations.json": json.dumps(limitations, ensure_ascii=False, sort_keys=True, separators=(",", ":")),
    }
    if status in {"succeeded", "partial"}:
        manifest["result"] = "result.json"
        files["result.json"] = value
    else:
        error = value.get("error") if isinstance(value.get("error"), dict) else {
            "error_code": str(value.get("error_code") or "module_failed"),
            "message": str(value.get("message") or value.get("reason") or "模块未返回可用结果。"),
        }
        manifest["error"] = "error.json"
        files["error.json"] = error
    files["manifest.json"] = manifest
    return files, value


def _sha256(value: object) -> str:
    encoded = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), default=str).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def _validate_report_record(record: Mapping[str, Any], report_run_id: str) -> None:
    """Recheck existing report proofs before exposing facts or artifact metadata."""
    if record.get("report_run_id") != report_run_id:
        raise ValidationError("ReportRun identity does not match its stored key")
    request, manifest, artifacts = (record.get(key) for key in ("report_request", "artifact_manifest", "artifacts"))
    if not isinstance(request, dict) or _sha256(request) != record.get("expected_report_file_hash"):
        raise ValidationError("ReportRun request content does not match its stored proof")
    for field in ("report_run_id", "task_id", "tenant_id"):
        if request.get(field) not in (None, "") and request[field] != record.get(field):
            raise ValidationError("ReportRun request identity does not match its stored scope")
    if not isinstance(manifest, list) or not manifest or _sha256(manifest) != record.get("expected_artifact_manifest_hash"):
        raise ValidationError("ReportRun artifact manifest does not match its stored proof")
    if not isinstance(artifacts, list) or not artifacts or len(artifacts) != len(manifest):
        raise ValidationError("ReportRun artifacts do not match the manifest")
    metadata = []
    names = set()
    for artifact in artifacts:
        if not isinstance(artifact, dict):
            raise ValidationError("ReportRun artifact is invalid")
        name = _report_artifact_name(artifact.get("name"))
        if name in names or name != artifact.get("name"):
            raise ValidationError("ReportRun artifact names are invalid or duplicated")
        names.add(name)
        metadata.append({key: artifact.get(key) for key in ("name", "content_type", "sha256", "size")})
    if metadata != manifest:
        raise ValidationError("ReportRun artifact metadata does not match the manifest")


def _decode_report_artifact(artifact: Mapping[str, Any]) -> bytes:
    encoded = artifact.get("content_base64")
    if not isinstance(encoded, str):
        raise ValidationError("Report artifact is invalid")
    try:
        content = base64.b64decode(encoded.encode("ascii"), validate=True)
    except (UnicodeEncodeError, ValueError) as error:
        raise ValidationError("Report artifact is invalid") from error
    if len(content) != artifact.get("size") or hashlib.sha256(content).hexdigest() != artifact.get("sha256"):
        raise ValidationError("Report artifact content does not match the manifest")
    return content


def _artifact_record(value: object) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise ValidationError("Report artifact must be an object")
    name = value.get("name")
    content_type = value.get("content_type")
    content = value.get("content")
    name = _report_artifact_name(name)
    if content_type not in {
        "text/html; charset=utf-8", "application/pdf", "application/javascript", "text/javascript", "text/css",
        "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
        "image/png", "image/jpeg", "image/gif", "image/webp", "image/svg+xml",
    }:
        raise ValidationError("Report artifact content_type is not allowed")
    if not isinstance(content, bytes) or not content:
        raise ValidationError("Report artifact content must be non-empty bytes")
    digest = hashlib.sha256(content).hexdigest()
    return {"name": name, "content_type": content_type, "sha256": digest, "size": len(content), "content_base64": base64.b64encode(content).decode("ascii")}


def _report_artifact_name(value: object) -> str:
    if not isinstance(value, str) or "\\" in value or len(value) > 320:
        raise ValidationError("Report artifact name is invalid")
    path = PurePosixPath(value)
    if path.is_absolute() or not path.parts or any(
        part in {"", ".", ".."} or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}", part)
        for part in path.parts
    ):
        raise ValidationError("Report artifact name is invalid")
    return path.as_posix()


def _report_visible(identity: SessionIdentity, record: dict[str, Any]) -> bool:
    scope = record.get("access_scope")
    return isinstance(scope, dict) and identity.role.value in scope.get("roles", []) and identity.audience == scope.get("audience")


def _report_projection(record: dict[str, Any]) -> dict[str, Any]:
    request = record.get("report_request")
    request = request if isinstance(request, dict) else {}
    subject_ref = request.get("subject_ref")
    subject_ref = subject_ref if isinstance(subject_ref, dict) else {}
    delivery_mode = subject_ref.get("delivery_mode", request.get("delivery_mode"))
    delivery_mode = str(delivery_mode) if delivery_mode in {"single", "combined", "batch", "comparison", "quote"} else None
    artifacts = record.get("artifact_manifest")
    artifacts = artifacts if isinstance(artifacts, list) else []
    return {
        "task_id": record["task_id"],
        "report_run_id": record["report_run_id"],
        "status": record["status"],
        "created_at": record["created_at"],
        "title": (request.get("metadata") or {}).get("title"),
        "output_type": request.get("output_type"),
        "delivery_mode": delivery_mode,
        "comparison": delivery_mode == "comparison",
        "format": request.get("format"),
        "manual_edit": request.get("manual_edit") is True,
        "source_report_run_id": request.get("source_report_run_id") if request.get("manual_edit") is True else None,
        "artifacts": [
            {
                **{key: item.get(key) for key in ("name", "content_type", "size")},
                "display_name": _artifact_display_name(request, item),
            }
            for item in artifacts if isinstance(item, dict)
        ],
    }


def _artifact_display_name(request: Mapping[str, Any], artifact: Mapping[str, Any]) -> str:
    name = PurePosixPath(str(artifact.get("name", "artifact"))).name
    metadata = request.get("metadata")
    title = metadata.get("title") if isinstance(metadata, Mapping) else None
    content_type = str(artifact.get("content_type", ""))
    if (
        isinstance(title, str)
        and 0 < len(title.strip()) <= 120
        and not any(ord(character) < 32 for character in title)
        and content_type in {
            "text/html; charset=utf-8", "application/pdf",
            "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
        }
    ):
        suffix = {
            "application/pdf": ".pdf",
            "application/vnd.openxmlformats-officedocument.wordprocessingml.document": ".docx",
        }.get(content_type, ".html")
        return f"{title.strip()}{suffix}"
    return name


def _report_module(module: str) -> str:
    return {"payoffer": "payoff", "pricer": "pricing", "backtester": "backtest"}[module]


def _source_id(tenant_id: str, task_id: str, analysis_case_id: str) -> str:
    parts = (tenant_id, task_id, analysis_case_id)
    if any(not re.fullmatch(r"[A-Za-z0-9_.-]+", item) for item in parts):
        raise ValidationError("formal report source identity is invalid")
    return "source_" + "__".join(parts)


def _report_evidence_key(reference: Mapping[str, Any]) -> tuple[str, ...]:
    return tuple(str(reference.get(field) or "") for field in (
        "module", "tenant_id", "task_id", "run_id",
        "expected_result_file_hash", "expected_artifact_manifest_hash",
    ))


def _report_candidate(record: dict[str, Any], verified_contract: dict[str, Any]) -> dict[str, Any]:
    result = record["result"]
    if not isinstance(result, dict):
        raise ValidationError("formal report source result is invalid")
    contract = verified_contract
    identity = contract.get("identity") if isinstance(contract, dict) else None
    if not isinstance(identity, dict):
        raise ValidationError("formal report source is missing current contract identity")
    product_id = str(identity.get("product_id") or "").strip()
    if not product_id:
        raise ValidationError("formal report source is missing product_id")
    product_name = str(identity.get("name_zh") or product_id)
    rule_revision = identity.get("rule_revision")
    if isinstance(rule_revision, bool) or not isinstance(rule_revision, int) or rule_revision <= 0:
        raise ValidationError("formal report source is missing rule_revision")
    analysis_case_id = str(record.get("analysis_case_id") or "").strip()
    if not analysis_case_id:
        raise ValidationError("formal report source is missing analysis_case_id")
    candidate_id = str(result.get("candidate_id") or "").strip()
    if not candidate_id:
        raise ValidationError("formal report source is missing candidate_id")
    price_convention = identity.get("price_convention")
    if isinstance(price_convention, str) and price_convention in {"normalized_100", "absolute_market"}:
        price_projection: dict[str, Any] = {"spot": "close", "contract_basis": price_convention}
    elif isinstance(price_convention, dict):
        price_projection = dict(price_convention)
    else:
        price_projection = {}
    analysis_basis_id = f"basis-{analysis_case_id}"
    underlyings = identity.get("underlyings")
    if not isinstance(underlyings, list) or not all(isinstance(value, str) and value for value in underlyings):
        raise ValidationError("formal report source is missing contract underlyings")
    currency = str(identity.get("currency") or "").strip()
    if not currency:
        raise ValidationError("formal report source is missing contract currency")
    return {
        "candidate_id": candidate_id,
        "product_id": product_id,
        "product_name": product_name,
        "rule_revision": rule_revision,
        "analysis_basis_id": analysis_basis_id,
        "analysis_case_id": analysis_case_id,
        "underlyings": list(underlyings),
        "currency": currency,
        "price_convention": price_projection,
        # A report initiated from a user-selected module result has no
        # Recommender candidate to inherit.  Preserve that distinction in a
        # concise, public explanation instead of fabricating a market view or
        # downgrading an otherwise verified run to a legacy record.
        "rank": 1,
        "reason": "本报告围绕当前已选结构，依据已验证的模块结果整理。",
        "suitable_for": [],
        "not_suitable_for": [],
        "main_risks": ["结构收益取决于合同条款与市场路径，可能发生部分或全部本金损失。"],
        "library_status": "ready",
        "key_terms": [],
        "evidence_refs": [],
        "module_run_refs": {}, "module_run_options": {},
    }


def _verified_payoff_summary(result, result_hash):
    """Project existing controlled payoff facts, never infer global loss bounds."""
    facts = result.get("reporter_payoff_facts")
    if not isinstance(facts, dict) or facts.get("projection_status") != "controlled_percent_machine_facts":
        return {"available": False, "result_path": ["reporter_payoff_facts"]}
    encoded = json.dumps(facts, ensure_ascii=False, allow_nan=False, sort_keys=True)
    return {"available": True, "source": "verified_payoffer_result",
            "fact_ref": "payoff_" + hashlib.sha256((result_hash + encoded).encode()).hexdigest()[:24],
            "result_path": ["reporter_payoff_facts"],
            "value_encoding": "percentage_points", "global_bounds_inferred": False,
            **({"facts": facts} if len(encoded) <= 16000 else {"read_required": True})}


def _contract_risk_facts(contract: ResolvedContract, artifact_hash: str) -> list[dict[str, Any]]:
    from runtime.contracts.contract_api import contract_loss_bound

    facts = []
    def add(metric, label, value, evidence, unit="ratio"):
        facts.append({"fact_ref": _fact_ref(artifact_hash, "resolved_contract."+metric, value),
                      "metric": metric, "label": label, "value": value, "unit": unit,
                      "value_encoding": "decimal_ratio" if unit == "ratio" else "number",
                      "source": "contract_terms", "evidence": evidence})
    margin = contract.terms.get("margin_call")
    if isinstance(margin, bool):
        add("margin_call", "存在追加保证金要求", int(margin), {"term_key": "margin_call"}, "indicator")
    bound = contract_loss_bound(contract)
    if bound is not None:
        add("contract_loss_bound", "合同结算亏损上界", bound["value"], dict(bound))
    # These registered products consist of one long vanilla leg. No inference
    # from a non-negative payoff is sufficient to certify other structures.
    if contract.product_id in {"1.1", "1.2"}:
        quantity = contract.terms.get("n_C" if contract.product_id == "1.1" else "n_P")
        if type(quantity) in (int, float) and quantity > 0:
            # A flat settlement branch of a vanilla option attains the
            # certified lower bound. A conservative bound alone is insufficient.
            if bound is not None and any(
                branch["slope"] == 0 and branch["constant"] / contract.terms["S0"] == -bound["value"]
                for branch in bound["branches"]
            ):
                add("minimum_contract_return", "期权到期不行权时的合同净收益率", -bound["value"], dict(bound))
            add("long_only_legs", "仅含买入期权腿", 1, {"product_id": contract.product_id,
                "rule_revision": contract.identity["rule_revision"], "quantity": quantity}, "indicator")
    elif contract.product_id == "2.1":
        add("long_only_legs", "仅含买入期权腿", 0,
            {"product_id": contract.product_id, "rule_revision": contract.identity["rule_revision"],
             "long_strike": contract.terms["K1"], "short_strike": contract.terms["K2"]}, "indicator")
    return facts
