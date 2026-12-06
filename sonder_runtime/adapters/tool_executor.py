"""Canonical application-tool adapter.

This adapter owns the translation from the ``ToolExecutor`` port to the
guarded filesystem and workbench primitives.  The primitives remain the
authority for containment, authorization, and execution policy; this class
only maps their results into the application port's stable result shape.
"""
from __future__ import annotations

import json

from ..application.context import OperationContext
from ..application.ports.tool_executor import ToolCall, ToolResult
from ..application.ports.web import WebToolsDisabled
from .filesystem.typed import GuardedFileSystemAdapter


_NETWORK_REFUSAL_TOOLS = frozenset({
    "web_fetch", "web_search", "weather_lookup", "approximate_location_lookup",
    "fetch_artifact",
})


def _require_read(path, args, context: OperationContext) -> None:
    """Apply the secret/control-plane read guard ``file_read`` enforces.

    For the point-read tools whose primitives only resolve the path
    (``image_inspect``, ``artifact_risk_inspect``, ``verify_artifact``,
    ``archive_extract``): their hash, size, header or verdict is a read of
    the file, so a credential store is refused whatever the token and a
    protected path without developer authorization, exactly as the
    ``image_inspect`` server handler does before it calls the primitive.
    Only the knobs the call carries are honored; developer authorization is
    the scope's auth level.
    """
    import sonder_runtime.adapters.filesystem.file_ops as file_ops

    file_ops.require_read_access(
        str(path), extra_roots=args.get("extra_roots", ""),
        bypass=bool(args.get("bypass", False)),
        developer_authorized=context.auth_level in ("developer", "admin"),
    )


class ToolExecutorAdapter:
    """Execute the supported application tools through packaged guards."""

    def __init__(self, *, live_context=None) -> None:
        self._live_context = live_context

    def execute(self, call: ToolCall, context: OperationContext) -> ToolResult:
        args = dict(call.arguments or {})
        if context.expired:
            return ToolResult(
                ok=False,
                error_code="DeadlineExceeded",
                output="operation deadline exceeded",
            )
        if context.cancellation is not None and context.cancellation.cancelled:
            return ToolResult(
                ok=False,
                error_code="Cancelled",
                output="operation cancelled",
            )
        try:
            if call.tool == "json_patch":
                import sonder_runtime.adapters.filesystem.json_patch as json_patch_tool

                if "operations_json" in args and "operations" not in args:
                    args["operations"] = args.pop("operations_json")
                if "operations" not in args:
                    raise ValueError("json_patch needs operations (or operations_json)")
                res = json_patch_tool.patch_json(**args)
                return ToolResult(ok=True, output=json.dumps(res, sort_keys=True), evidence=res)
            if call.tool == "text_patch":
                import sonder_runtime.adapters.filesystem.text_patch as text_patch

                res = text_patch.text_patch(**args)
                return ToolResult(ok=True, output=json.dumps(res, sort_keys=True), evidence=res)
            if call.tool == "image_inspect":
                import sonder_runtime.adapters.filesystem.workbench as workbench

                res = workbench.image_inspect(
                    **args,
                    developer_authorized=context.auth_level in ("developer", "admin"),
                )
                return ToolResult(ok=True, output=json.dumps(res, sort_keys=True), evidence=res)
            if call.tool == "document_extract":
                import sonder_runtime.adapters.inspection.document_extract as document_extract

                res = document_extract.extract_document(
                    **args,
                    developer_authorized=context.auth_level in ("developer", "admin"),
                )
                return ToolResult(
                    ok=True,
                    output=document_extract.format_result(res),
                    evidence=res,
                )
            if call.tool == "media_inspect":
                import sonder_runtime.adapters.inspection.media_inspect as media_inspect

                res = media_inspect.inspect_media(
                    **args,
                    developer_authorized=context.auth_level in ("developer", "admin"),
                )
                return ToolResult(
                    ok=True,
                    output=media_inspect.format_result(res),
                    evidence=res,
                )
            if call.tool == "code_metrics":
                import sonder_runtime.adapters.inspection.code_metrics as code_metrics

                _require_read(args.get("path", "."), args, context)
                res = code_metrics.analyze_code_metrics(
                    **args,
                    developer_authorized=context.auth_level in ("developer", "admin"),
                )
                return ToolResult(
                    ok=True,
                    output=code_metrics.format_result(res),
                    evidence=res,
                )
            if call.tool == "schema_validate":
                import sonder_runtime.adapters.inspection.schema_validate as schema_validate

                _require_read(args["path"], args, context)
                if args.get("schema_path"):
                    _require_read(args["schema_path"], args, context)
                res = schema_validate.validate_schema(
                    **args,
                    developer_authorized=context.auth_level in ("developer", "admin"),
                )
                return ToolResult(
                    ok=True,
                    output=schema_validate.format_result(res),
                    evidence=res,
                )
            if call.tool == "language_matrix":
                import sonder_runtime.adapters.inspection.language_matrix as language_matrix

                res = language_matrix.inspect_language_matrix(**args)
                return ToolResult(
                    ok=True,
                    output=language_matrix.format_result(res),
                    evidence=res,
                )
            if call.tool == "math_eval":
                import sonder_runtime.adapters.inspection.math_eval as math_eval_mod

                res = math_eval_mod.math_eval(**args)
                return ToolResult(
                    ok=bool(res.get("ok")),
                    output=json.dumps(res, sort_keys=True),
                    evidence=res,
                )
            if call.tool == "logic_verify":
                import sonder_runtime.adapters.inspection.logic_verify as logic_verify_mod

                res = logic_verify_mod.logic_verify(**args)
                return ToolResult(
                    ok=bool(res.get("ok")),
                    output=json.dumps(res, sort_keys=True),
                    evidence=res,
                )
            if call.tool == "regex_lab":
                import sonder_runtime.adapters.inspection.regex_lab as regex_lab_mod

                res = regex_lab_mod.regex_lab(**args)
                return ToolResult(
                    ok=bool(res.get("ok")),
                    output=json.dumps(res, sort_keys=True),
                    evidence=res,
                )
            if call.tool == "code_graph":
                import sonder_runtime.adapters.inspection.code_graph as code_graph_mod

                _require_read(args.get("root", "."), args, context)
                res = code_graph_mod.code_graph(**args)
                return ToolResult(
                    ok=bool(res.get("ok")),
                    output=json.dumps(res, sort_keys=True),
                    evidence=res,
                )
            if call.tool == "diff_semantic":
                import sonder_runtime.adapters.inspection.diff_semantic as diff_semantic_mod

                if args.get("path_a"):
                    _require_read(args["path_a"], args, context)
                if args.get("path_b"):
                    _require_read(args["path_b"], args, context)
                res = diff_semantic_mod.diff_semantic(**args)
                return ToolResult(
                    ok=bool(res.get("ok")),
                    output=json.dumps(res, sort_keys=True),
                    evidence=res,
                )
            if call.tool == "reasoning_board":
                import sonder_runtime.adapters.inspection.reasoning_board as reasoning_board_mod

                owner = str(getattr(context, "owner_id", "") or getattr(context, "principal", "") or "local")
                clean_args = {k: v for k, v in args.items() if k != "owner"}
                res = reasoning_board_mod.reasoning_board(owner=owner, **clean_args)
                return ToolResult(
                    ok=bool(res.get("ok")),
                    output=json.dumps(res, sort_keys=True),
                    evidence=res,
                )
            if call.tool in ("scratchpad_read", "scratchpad_write", "scratchpad_delete"):
                from pathlib import Path as _Path

                from sonder_runtime.adapters.persistence.scratchpad_store import ScratchpadStore
                from sonder_runtime.adapters.security import approval_ledger as _approval_ledger
                from sonder_runtime.domain.memory.scratchpad import ScratchpadPolicy
                from sonder_runtime.platform import paths as _runtime_paths
                from sonder_runtime.platform.config import load_config as _load_config
                from sonder_runtime.platform.logging import redactor_for_config as _redactor_for_config

                # Same owner order and redaction as the MCP path
                # (bootstrap/scratchpad.py resolve_owner and get_store), so a note
                # written through either path lands in the same bucket, redacted
                # the same way.
                owner = ""
                for attr in ("owner_id", "principal", "account_id"):
                    val = getattr(context, attr, None)
                    if val and str(val).strip():
                        owner = str(val).strip()
                        break
                owner = owner or str(_approval_ledger.current_owner() or "local")
                home = getattr(context, "sonder_home", None) or _runtime_paths.default_home()
                cfg_file = _Path(home) / "sonder.toml"
                store = ScratchpadStore(
                    home,
                    ScratchpadPolicy(),
                    redactor=_redactor_for_config(_load_config(cfg_file if cfg_file.is_file() else None)),
                )
                if call.tool == "scratchpad_read":
                    note_name = str(args.get("name") or "").strip()
                    query_text = str(args.get("query") or "").strip()
                    if note_name:
                        res = store.read(
                            owner,
                            note_name,
                            start_line=args.get("start_line", 1),
                            max_lines=args.get("max_lines", 200),
                        )
                    elif query_text:
                        res = store.search(owner, query_text)
                    else:
                        res = store.list_notes(owner, tag=str(args.get("tag") or ""))
                elif call.tool == "scratchpad_write":
                    res = store.write(
                        owner,
                        str(args.get("name") or ""),
                        str(args.get("content") or ""),
                        mode=str(args.get("mode") or "replace"),
                        tags=args.get("tags"),
                    )
                else:
                    res = store.delete(owner, str(args.get("name") or ""))
                return ToolResult(
                    ok=bool(res.get("ok")),
                    output=json.dumps(res, ensure_ascii=False, sort_keys=True),
                    evidence=res,
                )
            if call.tool == "symbol_verify":
                import sonder_runtime.adapters.inspection.symbol_verify as symbol_verify_mod

                if args.get("root"):
                    _require_read(args["root"], args, context)
                res = symbol_verify_mod.symbol_verify(**args)
                return ToolResult(
                    ok=bool(res.get("ok")),
                    output=json.dumps(res, sort_keys=True),
                    evidence=res,
                )
            if call.tool == "citation_audit":
                import sonder_runtime.adapters.inspection.citation_audit as citation_audit_mod

                if args.get("root"):
                    _require_read(args["root"], args, context)
                res = citation_audit_mod.citation_audit(**args)
                return ToolResult(
                    ok=bool(res.get("ok")),
                    output=json.dumps(res, sort_keys=True),
                    evidence=res,
                )
            if call.tool == "fact_cross_check":
                import sonder_runtime.adapters.inspection.fact_cross_check as fact_cross_check_mod

                res = fact_cross_check_mod.fact_cross_check(**args)
                return ToolResult(
                    ok=bool(res.get("ok")),
                    output=json.dumps(res, sort_keys=True),
                    evidence=res,
                )
            if call.tool == "consistency_check":
                import sonder_runtime.adapters.inspection.consistency_check as consistency_check_mod

                res = consistency_check_mod.consistency_check(**args)
                return ToolResult(
                    ok=bool(res.get("ok")),
                    output=json.dumps(res, sort_keys=True),
                    evidence=res,
                )
            if call.tool == "plan_fallback":
                import sonder_runtime.adapters.inspection.plan_fallback as plan_fallback_mod

                res = plan_fallback_mod.plan_fallback(**args)
                return ToolResult(
                    ok=bool(res.get("ok")),
                    output=json.dumps(res, sort_keys=True),
                    evidence=res,
                )
            if call.tool == "runtime_resilience_check":
                import sonder_runtime.adapters.inspection.runtime_resilience as runtime_resilience_mod

                res = runtime_resilience_mod.runtime_resilience_check()
                return ToolResult(
                    ok=bool(res.get("ok")),
                    output=json.dumps(res, sort_keys=True),
                    evidence=res,
                )
            if call.tool == "prompt_shield":
                import sonder_runtime.adapters.inspection.prompt_shield as prompt_shield_mod

                res = prompt_shield_mod.prompt_shield(**args)
                return ToolResult(
                    ok=bool(res.get("ok")),
                    output=json.dumps(res, sort_keys=True),
                    evidence=res,
                )
            if call.tool == "error_diagnose":
                import sonder_runtime.adapters.inspection.error_diagnose as error_diagnose_mod

                res = error_diagnose_mod.error_diagnose(**args)
                return ToolResult(
                    ok=bool(res.get("ok")),
                    output=json.dumps(res, sort_keys=True),
                    evidence=res,
                )
            if call.tool == "code_audit":
                import sonder_runtime.adapters.inspection.code_audit as code_audit_mod

                res = code_audit_mod.code_audit(**args)
                return ToolResult(
                    ok=bool(res.get("ok")),
                    output=json.dumps(res, sort_keys=True),
                    evidence=res,
                )
            if call.tool == "data_transform":
                import sonder_runtime.adapters.inspection.data_transform as data_transform_mod

                res = data_transform_mod.data_transform(**args)
                return ToolResult(
                    ok=bool(res.get("ok")),
                    output=json.dumps(res, sort_keys=True),
                    evidence=res,
                )
            if call.tool == "learn_tool":
                import sonder_runtime.adapters.inspection.learn_tool as learn_tool_mod

                res = learn_tool_mod.learn_tool(**args)
                return ToolResult(
                    ok=bool(res.get("ok")),
                    output=json.dumps(res, sort_keys=True),
                    evidence=res,
                )
            if call.tool in {"process_list", "process_memory_risk_inspect"}:
                import sonder_runtime.adapters.process_risk as process_risk

                operation = (
                    "list_processes" if call.tool == "process_list"
                    else "inspect_process_memory"
                )
                res = getattr(process_risk, operation)(**args)
                return ToolResult(
                    ok=bool(res.get("ok")),
                    output=json.dumps(res, sort_keys=True),
                    evidence=res,
                )
            if call.tool == "artifact_risk_inspect":
                import sonder_runtime.adapters.artifact_risk as artifact_risk

                _require_read(args["path"], args, context)
                res = artifact_risk.inspect_artifact(**args)
                return ToolResult(
                    ok=True,
                    output=artifact_risk.format_result(res),
                    evidence=res,
                )
            if call.tool == "archive_create":
                from sonder_runtime.adapters.archive_create import (
                    ArchiveCreateAdapter,
                    format_result,
                )
                from sonder_runtime.application.ports.archive_create import (
                    ArchiveCreateRequest,
                )

                archive_request = ArchiveCreateRequest(
                    root=args.pop("root"),
                    inputs_json=args.pop("inputs_json"),
                    destination=args.pop("destination"),
                    developer_authorized=context.auth_level in ("developer", "admin"),
                    **args,
                )
                res = ArchiveCreateAdapter().create_archive(archive_request)
                return ToolResult(
                    ok=bool(res.get("ok")),
                    output=format_result(res),
                    evidence=res,
                )
            if call.tool == "archive_extract":
                import sonder_runtime.adapters.inspection.archive_tools as archive_tools

                archive_args = dict(args)
                archive_args["source_path"] = archive_args.pop("source")
                archive_args["destination_path"] = archive_args.pop("destination")
                _require_read(archive_args["source_path"], archive_args, context)
                res = archive_tools.extract_archive(
                    **archive_args,
                    developer_authorized=context.auth_level in ("developer", "admin"),
                )
                return ToolResult(
                    ok=bool(res.get("ok")),
                    output=archive_tools.format_result(res),
                    evidence=res,
                )
            if call.tool == "secret_scan":
                import sonder_runtime.adapters.secret_scan as secret_scan

                res = secret_scan.scan(**args)
                return ToolResult(
                    ok=bool(res.get("ok")),
                    output=secret_scan.format_result(res), evidence=res,
                )
            if call.tool == "web_fetch":
                import sonder_runtime.adapters.web_fetch as web_fetch

                res = web_fetch.fetch(context=context, **args)
                evidence = {
                    key: value for key, value in res.items()
                    if key != "text"
                }
                return ToolResult(
                    ok=bool(res.get("ok")),
                    output=web_fetch.format_result(res), evidence=evidence,
                )
            if call.tool == "web_search":
                import sonder_runtime.adapters.web_search as web_search

                res = web_search.search(context=context, **args)
                return ToolResult(
                    ok=bool(res.get("ok")),
                    output=web_search.format_result(res),
                    evidence={"query": res.get("query"), "count": len(res.get("results", []))},
                )
            if call.tool == "weather_lookup":
                import sonder_runtime.adapters.weather as weather

                res = weather.lookup(context=context, **args)
                return ToolResult(
                    ok=bool(res.get("ok")), output=weather.format_result(res),
                    evidence={"location": res.get("location")},
                )
            if call.tool == "approximate_location_lookup":
                import sonder_runtime.adapters.location as location

                res = location.lookup(context=context, **args)
                return ToolResult(
                    ok=bool(res.get("ok")), output=location.format_result(res),
                    evidence={"label": res.get("label")},
                )
            if call.tool in {"fetch_artifact", "verify_artifact"}:
                import sonder_runtime.adapters.artifact_fetch as artifact_fetch

                if call.tool == "fetch_artifact":
                    if not context.cloud_allowed:
                        raise PermissionError("artifact fetch requires explicit cloud consent")
                    res = artifact_fetch.fetch_artifact(**args)
                    output = artifact_fetch.format_fetch_result(res)
                else:
                    _require_read(args["path"], args, context)
                    res = artifact_fetch.verify_artifact(**args)
                    output = artifact_fetch.format_verify_result(res)
                return ToolResult(
                    ok=bool(res.get("ok")), output=output, evidence=res,
                )
            if call.tool in {"file_copy", "file_move"}:
                import sonder_runtime.adapters.filesystem.file_ops as file_ops

                operation = "copy_file" if call.tool == "file_copy" else "move_file"
                res = getattr(file_ops, operation)(**args)
                return ToolResult(ok=True, output=json.dumps(res, sort_keys=True), evidence=res)
            if call.tool == "file_batch_write":
                import sonder_runtime.adapters.filesystem.file_ops as file_ops

                if "operations_json" in args and "operations" not in args:
                    args["operations"] = args.pop("operations_json")
                if "operations" not in args:
                    raise ValueError("file_batch_write needs operations (or operations_json)")
                res = file_ops.batch_write_files(**args)
                return ToolResult(ok=True, output=json.dumps(res, sort_keys=True), evidence=res)
            if call.tool == "file_delete":
                import sonder_runtime.adapters.filesystem.file_ops as file_ops

                res = file_ops.delete_path(**args)
                return ToolResult(ok=True, output=json.dumps(res, sort_keys=True), evidence=res)
            if call.tool == "file_find":
                import sonder_runtime.adapters.filesystem.file_ops as file_ops

                res = file_ops.find_files(**args)
                return ToolResult(ok=True, output=json.dumps(res, sort_keys=True), evidence=res)
            if call.tool == "file_read_range":
                import sonder_runtime.adapters.filesystem.file_ops as file_ops
                import sonder_runtime.adapters.filesystem.workbench as workbench

                # The same secret/control-plane read guard the in-module read
                # tools enforce, applied before the workbench primitive is
                # touched: a bounded line range of a secret is still a read
                # of a secret.
                developer_authorized = bool(args.pop("developer_authorized", False)) or (
                    context.auth_level in ("developer", "admin")
                )
                file_ops.require_read_access(
                    args["path"], extra_roots=args.get("extra_roots", ""),
                    bypass=bool(args.get("bypass", False)),
                    developer_authorized=developer_authorized,
                )
                res = workbench.read_line_range(**args)
                return ToolResult(ok=True, output=json.dumps(res, sort_keys=True), evidence=res)
            if call.tool in {"directory_tree", "text_search", "script_search", "program_search"}:
                import sonder_runtime.adapters.filesystem.workbench as workbench

                res = getattr(workbench, call.tool)(**args)
                return ToolResult(ok=True, output=json.dumps(res, sort_keys=True), evidence=res)
            if call.tool == "run_program":
                import sonder_runtime.adapters.filesystem.workbench as workbench

                res = workbench.run_program(**args)
                return ToolResult(
                    ok=bool(res.get("ok")),
                    output=str(res.get("stdout", "")),
                    evidence=res,
                )
            if call.tool == "run_script":
                import sonder_runtime.adapters.artifact_risk as artifact_risk
                import sonder_runtime.adapters.filesystem.workbench as workbench

                # The same execution-risk gate as the script_run tool: the
                # configured policy applies to every script launch surface.
                path = args.pop("path")
                risk_policy = args.pop("risk_policy", "")
                trusted_roots = args.get("extra_roots", "") if args.get("bypass") else ""
                try:
                    risk, res = artifact_risk.run_script_under_policy(
                        path,
                        lambda sealed: workbench.run_script(
                            path, sealed_script=sealed, **args
                        ),
                        requested=risk_policy,
                        extra_roots=trusted_roots,
                    )
                except artifact_risk.ArtifactRiskDenied as exc:
                    return ToolResult(
                        ok=False,
                        error_code="ArtifactRiskDenied",
                        output="execution denied by effective policy %s: %s"
                        % (
                            exc.result.get("policy", "unknown"),
                            artifact_risk.format_result(exc.result),
                        ),
                        evidence={"artifact_risk": exc.result},
                    )
                res = dict(res)
                res["artifact_risk"] = risk
                return ToolResult(
                    ok=bool(res.get("ok")),
                    output=str(res.get("stdout", "")),
                    evidence=res,
                )
            if call.tool == "read_file":
                from pathlib import Path

                from sonder_runtime.application.ports.filesystem import (
                    FileSystemOperation,
                    FileSystemRequest,
                    FileSystemResource,
                )

                request = FileSystemRequest(
                    operation=FileSystemOperation.READ,
                    resource=FileSystemResource(Path(args.pop("path"))),
                    max_bytes=args.pop("max_bytes", 256_000),
                    extra_roots=args.pop("extra_roots", ""),
                    bypass=args.pop("bypass", False),
                    developer_authorized=bool(args.pop("developer_authorized", False)) or (
                        context.auth_level in ("developer", "admin")
                    ),
                )
                if args:
                    raise TypeError("unsupported read_file arguments: %s" % sorted(args))
                typed = GuardedFileSystemAdapter().read(request, context)
                return ToolResult(
                    ok=True,
                    output=typed.content.decode("utf-8", errors="replace"),
                    evidence={
                        "path": str(typed.observation.resource.path),
                        "bytes": typed.observation.bytes_read,
                        "truncated": bool(typed.truncated),
                    },
                )
            if call.tool == "load_skill":
                import hashlib
                from pathlib import Path

                from sonder_runtime.adapters.filesystem import file_ops
                from sonder_runtime.application.live_context import (
                    LiveAgentContextProducer,
                    current_live_context,
                )

                skill_name = args.pop("name")
                raw_root = args.pop("root", None)
                max_bytes = args.pop("max_bytes", None)
                if args:
                    raise TypeError(f"unsupported load_skill arguments: {sorted(args)}")
                if raw_root is not None:
                    candidate = Path(str(raw_root))
                    if context.workspace_roots:
                        base_root = Path(context.workspace_roots[0])
                        target_root = candidate if candidate.is_absolute() else base_root / candidate
                        if not LiveAgentContextProducer._is_redirected(target_root):
                            resolved_target = target_root.resolve()
                            if not any(
                                LiveAgentContextProducer._inside(resolved_target, Path(ws).resolve())
                                for ws in context.workspace_roots
                            ):
                                return ToolResult(
                                    ok=False,
                                    error_code="FORBIDDEN",
                                    output=json.dumps(
                                        {
                                            "ok": False,
                                            "error_code": "FORBIDDEN",
                                            "message": "skill root exceeds workspace scope",
                                        },
                                        sort_keys=True,
                                        separators=(",", ":"),
                                    ),
                                )
                    else:
                        _require_read(candidate, {}, context)
                        target_root = candidate
                elif context.workspace_roots:
                    target_root = Path(context.workspace_roots[0])
                else:
                    target_root = Path(file_ops.workspace_root())
                producer = current_live_context()
                if producer is None:
                    configured = self._live_context
                    producer = (
                        configured()
                        if callable(configured)
                        else (configured if configured is not None else LiveAgentContextProducer())
                    )
                try:
                    content = producer.read_skill(target_root, skill_name, max_bytes=max_bytes)
                except KeyError as exc:
                    msg = f"unknown skill: {str(skill_name).strip()}"
                    del exc
                    return ToolResult(
                        ok=False,
                        error_code="SKILL_NOT_FOUND",
                        output=json.dumps(
                            {"ok": False, "error_code": "SKILL_NOT_FOUND", "message": msg},
                            sort_keys=True,
                            separators=(",", ":"),
                        ),
                    )
                except ValueError as exc:
                    text = str(exc)
                    if "exceeds byte limit" in text or "max_bytes" in text:
                        code = "SKILL_TOO_LARGE"
                    elif (
                        "untrusted path" in text
                        or "must not be a link" in text
                        or "unavailable" in text
                    ):
                        code = "UNTRUSTED_SKILL_PATH"
                    else:
                        code = "INVALID_SKILL_REQUEST"
                    return ToolResult(
                        ok=False,
                        error_code=code,
                        output=json.dumps(
                            {"ok": False, "error_code": code, "message": text[:300]},
                            sort_keys=True,
                            separators=(",", ":"),
                        ),
                    )
                encoded = content.encode("utf-8")
                digest = hashlib.sha256(encoded).hexdigest()
                clean_name = str(skill_name).strip()
                payload = {
                    "ok": True,
                    "name": clean_name,
                    "content": content,
                    "bytes": len(encoded),
                    "sha256": digest,
                }
                return ToolResult(
                    ok=True,
                    output=json.dumps(
                        payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")
                    ),
                    evidence={"name": clean_name, "bytes": len(encoded), "sha256": digest},
                )
            if call.tool in {"write_file", "edit_file", "make_directory"}:
                import sonder_runtime.adapters.filesystem.file_ops as file_ops

                res = getattr(file_ops, call.tool)(**args)
                data = res if isinstance(res, dict) else {"result": res}
                return ToolResult(ok=True, output=json.dumps(data, sort_keys=True), evidence=data)
            return ToolResult(
                ok=False,
                error_code="unknown_tool",
                output="unsupported tool: %s" % call.tool,
            )
        except (PermissionError, ValueError, OSError, KeyError, TypeError) as exc:
            return ToolResult(
                ok=False, error_code=type(exc).__name__, output=str(exc)
            )
        except WebToolsDisabled as exc:
            # The default-off egress gate is a refusal, not a fault: report it
            # like any other guard so no surface turns it into an internal error.
            return ToolResult(
                ok=False, error_code="WebToolsDisabled", output=str(exc)
            )
        except RuntimeError as exc:
            # The transactional primitives (batch write, JSON patch, text
            # patch) refuse with a structured report on their exception. The
            # report is the failure's output, so a surface can render it as
            # the primitive's own callers always have; anything else is a
            # real fault and propagates.
            report = getattr(exc, "report", None)
            if not isinstance(report, dict):
                if call.tool in _NETWORK_REFUSAL_TOOLS:
                    # The network adapters refuse with RuntimeError when web
                    # tools are disabled or every provider failed: an
                    # operator-visible outcome, not a runtime fault.
                    return ToolResult(
                        ok=False, error_code=type(exc).__name__, output=str(exc),
                    )
                raise
            return ToolResult(
                ok=False, error_code=type(exc).__name__,
                output=json.dumps(report, sort_keys=True, default=str), evidence=report,
            )
