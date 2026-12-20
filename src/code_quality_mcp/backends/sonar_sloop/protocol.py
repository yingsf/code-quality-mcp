"""SLOOP JSON-RPC 协议消息载体（DTO）构造器

严格对齐 sonarlint-core 12.x 独立模式（Standalone Mode）契约，
显式禁用遥测、内嵌 HTTP 服务与云端同步，保证 100% 本地离线运行。
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from pathlib import Path
from typing import Any

from code_quality_mcp import __version__
from code_quality_mcp.config import DEFAULT_TEST_PATTERNS, RuleOverride
from code_quality_mcp.core.path_utils import is_test_file, resolve_clean_path, to_file_uri

_SUFFIX_TO_SLOOP_LANGUAGE: dict[str, str] = {
    ".py": "PYTHON",
    ".pyi": "PYTHON",
    ".java": "JAVA",
    ".yml": "YAML",
    ".yaml": "YAML",
    ".json": "JSON",
    ".xml": "XML",
    ".html": "HTML",
    ".htm": "HTML",
    ".js": "JS",
    ".jsx": "JS",
    ".ts": "TS",
    ".tsx": "TS",
    ".go": "GO",
}


def build_standalone_rule_config(
    rules: Mapping[str, RuleOverride],
) -> dict[str, dict[str, Any]]:
    """将用户配置的 Sonar 规则覆盖项转换为 SLOOP standaloneRuleConfigByKey 结构"""
    payload: dict[str, dict[str, Any]] = {}
    for rule_key, override in rules.items():
        if rule_key.startswith(("docstring:", "javadoc:")):
            continue
        payload[rule_key] = {
            "isActive": override.is_active,
            "paramValueByKey": dict(override.params),
        }
    return payload


def build_initialize_params(
    *,
    storage_root: Path,
    work_dir: Path,
    sonarlint_user_home: Path,
    plugin_paths: Iterable[Path],
    enabled_languages: Iterable[str],
    rules: Mapping[str, RuleOverride],
) -> dict[str, Any]:
    """构造 SLOOP initialize 请求参数（100% 离线 Standalone 模式）"""
    for folder in (storage_root, work_dir, sonarlint_user_home):
        folder.mkdir(parents=True, exist_ok=True)

    return {
        "clientConstantInfo": {
            "name": "code-quality-mcp",
            "userAgent": f"code-quality-mcp/{__version__}",
        },
        "telemetryConstantAttributes": {
            "productKey": "code-quality-mcp",
            "productName": "Code Quality MCP",
            "productVersion": __version__,
            "ideVersion": "standalone",
            "additionalAttributes": {},
        },
        "httpConfiguration": {
            "sslConfiguration": {},
        },
        "backendCapabilities": [],
        "storageRoot": str(storage_root),
        "workDir": str(work_dir),
        "embeddedPluginPaths": [str(resolve_clean_path(p)) for p in plugin_paths],
        "connectedModeEmbeddedPluginPathsByKey": {},
        "enabledLanguagesInStandaloneMode": list(enabled_languages),
        "extraEnabledLanguagesInConnectedMode": [],
        "disabledPluginKeysForAnalysis": [],
        "sonarQubeConnections": [],
        "sonarCloudConnections": [],
        "sonarlintUserHome": str(sonarlint_user_home),
        "standaloneRuleConfigByKey": build_standalone_rule_config(rules),
        "isFocusOnNewCode": False,
        "languageSpecificRequirements": None,
        "automaticAnalysisEnabled": False,
        "telemetryMigration": None,
        "logLevel": "WARN",
    }


def build_client_file_dto(
    file_path: Path,
    *,
    project_root: Path,
    scope_id: str,
    test_patterns: tuple[str, ...] = DEFAULT_TEST_PATTERNS,
    is_test_override: bool | None = None,
) -> dict[str, Any]:
    """构造单个项目文件的 ClientFileDto 结构（严格使用规范化软链后的 URI）"""
    resolved_file = resolve_clean_path(file_path)
    resolved_root = resolve_clean_path(project_root)
    rel_posix = resolved_file.relative_to(resolved_root).as_posix()
    detected_lang = _SUFFIX_TO_SLOOP_LANGUAGE.get(resolved_file.suffix.lower())
    if detected_lang is None and resolved_file.name == "Dockerfile":
        detected_lang = "DOCKER"

    is_test = (
        is_test_override
        if is_test_override is not None
        else is_test_file(resolved_file, resolved_root, test_patterns)
    )
    return {
        "uri": to_file_uri(resolved_file),
        "ideRelativePath": rel_posix,
        "configScopeId": scope_id,
        "isTest": is_test,
        "charset": "UTF-8",
        "fsPath": str(resolved_file),
        "content": None,
        "detectedLanguage": detected_lang,
        "isUserDefined": True,
    }


def build_add_scope_notification(scope_id: str, project_name: str) -> dict[str, Any]:
    """构造 configuration/didAddConfigurationScopes 通知参数"""
    return {
        "addedScopes": [
            {
                "id": scope_id,
                "name": project_name,
                "parentId": None,
                "bindable": False,
                "binding": None,
            }
        ]
    }
