"""
Engine Capabilities & Feature Governance for Query Builder.
============================================================
Defines feature tiers (standard, advanced, disabled), engine capabilities registry,
presets, and validation exceptions.
"""

from __future__ import annotations

from dataclasses import dataclass, field, fields
from enum import Enum
from typing import Any


# Not StrEnum on purpose: StrEnum changes str()/format() output (value vs "FeatureTier.X"),
# which would silently alter serialized output for existing callers.
class FeatureTier(str, Enum):  # noqa: UP042
    """Classification tier for a query builder engine feature."""

    STANDARD = "standard"
    ADVANCED = "advanced"
    DISABLED = "disabled"


class DisabledFeatureError(ValueError):
    """
    Raised when a query spec attempts to compile or execute a feature that is
    explicitly disabled in the active EngineCapabilities.
    """

    def __init__(self, feature_name: str, message: str | None = None):
        self.feature_name = feature_name
        self.message = (
            message
            or f"Feature '{feature_name}' is disabled in the active engine capabilities. "
            f"Enable '{feature_name}' in EngineCapabilities or select a capability preset that permits it."
        )
        super().__init__(self.message)


@dataclass
class EngineCapabilities:
    """
    Defines the availability and tier classification of features supported by
    the Query Builder engine.
    """

    projections: FeatureTier = FeatureTier.STANDARD
    filters: FeatureTier = FeatureTier.STANDARD
    sorts: FeatureTier = FeatureTier.STANDARD
    joins: FeatureTier = FeatureTier.STANDARD
    distinct_limit: FeatureTier = FeatureTier.STANDARD
    visual_chart: FeatureTier = FeatureTier.STANDARD
    ctes: FeatureTier = FeatureTier.ADVANCED
    window_functions: FeatureTier = FeatureTier.ADVANCED
    analytical_grouping: FeatureTier = FeatureTier.ADVANCED
    vector_search: FeatureTier = FeatureTier.ADVANCED
    raw_sql: FeatureTier = FeatureTier.ADVANCED
    query_plan: FeatureTier = FeatureTier.ADVANCED
    calculated_fields: FeatureTier = FeatureTier.ADVANCED
    custom_expressions: FeatureTier = FeatureTier.ADVANCED
    schema_tools: FeatureTier = FeatureTier.ADVANCED
    custom_overrides: dict[str, FeatureTier] = field(default_factory=dict)

    def get_tier(self, feature_name: str) -> FeatureTier:
        """Returns the FeatureTier for a given feature key."""
        if feature_name in self.custom_overrides:
            return self.custom_overrides[feature_name]
        return getattr(self, feature_name, FeatureTier.STANDARD)

    def is_enabled(self, feature_name: str) -> bool:
        """Checks if a feature is enabled (either standard or advanced)."""
        return self.get_tier(feature_name) != FeatureTier.DISABLED

    def is_advanced(self, feature_name: str) -> bool:
        """Checks if a feature is classified as advanced."""
        return self.get_tier(feature_name) == FeatureTier.ADVANCED

    def require_feature(self, feature_name: str) -> None:
        """
        Validates that a feature is enabled. Raises DisabledFeatureError if disabled.
        """
        if not self.is_enabled(feature_name):
            raise DisabledFeatureError(feature_name)

    def require_spec_features(self, spec: dict[str, Any]) -> None:
        """Enforces capability checks for structural features present in a query spec."""
        if spec.get("ctes"):
            self.require_feature("ctes")
        if spec.get("window_functions"):
            self.require_feature("window_functions")
        if (
            spec.get("rollup")
            or spec.get("cube")
            or spec.get("grouping_sets")
            or spec.get("pivot")
        ):
            self.require_feature("analytical_grouping")
        if spec.get("vector_search") or spec.get("hybrid_search"):
            self.require_feature("vector_search")

    def to_dict(self) -> dict[str, str]:
        """Serializes capabilities to a dictionary of string values."""
        res: dict[str, str] = {
            "projections": self.projections.value,
            "filters": self.filters.value,
            "sorts": self.sorts.value,
            "joins": self.joins.value,
            "distinct_limit": self.distinct_limit.value,
            "visual_chart": self.visual_chart.value,
            "ctes": self.ctes.value,
            "window_functions": self.window_functions.value,
            "analytical_grouping": self.analytical_grouping.value,
            "vector_search": self.vector_search.value,
            "raw_sql": self.raw_sql.value,
            "query_plan": self.query_plan.value,
            "calculated_fields": self.calculated_fields.value,
            "custom_expressions": self.custom_expressions.value,
            "schema_tools": self.schema_tools.value,
        }
        for k, v in self.custom_overrides.items():
            res[k] = v.value if isinstance(v, FeatureTier) else str(v)
        return res

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> EngineCapabilities:
        """Constructs an EngineCapabilities instance from a dictionary."""
        kwargs: dict[str, Any] = {}
        overrides: dict[str, FeatureTier] = {}

        def parse_tier(val: Any) -> FeatureTier:
            if isinstance(val, FeatureTier):
                return val
            if isinstance(val, bool):
                return FeatureTier.STANDARD if val else FeatureTier.DISABLED
            s = str(val).lower()
            if s in ("standard", "std"):
                return FeatureTier.STANDARD
            if s in ("advanced", "adv"):
                return FeatureTier.ADVANCED
            if s in ("disabled", "off", "false", "none"):
                return FeatureTier.DISABLED
            return FeatureTier.STANDARD

        known_fields = {
            "projections",
            "filters",
            "sorts",
            "joins",
            "distinct_limit",
            "visual_chart",
            "ctes",
            "window_functions",
            "analytical_grouping",
            "vector_search",
            "raw_sql",
            "query_plan",
            "calculated_fields",
            "custom_expressions",
            "schema_tools",
        }

        for k, v in data.items():
            if k in known_fields:
                kwargs[k] = parse_tier(v)
            elif k != "custom_overrides":
                overrides[k] = parse_tier(v)

        return cls(**kwargs, custom_overrides=overrides)

    @classmethod
    def default(cls) -> EngineCapabilities:
        """Default capabilities: standard core, advanced analytical/vector/pipeline features."""
        return cls()

    @classmethod
    def simple_only(cls) -> EngineCapabilities:
        """
        Disables all advanced features, enforcing simple/standard-only queries.
        """
        return cls(
            ctes=FeatureTier.DISABLED,
            window_functions=FeatureTier.DISABLED,
            analytical_grouping=FeatureTier.DISABLED,
            vector_search=FeatureTier.DISABLED,
            raw_sql=FeatureTier.DISABLED,
            query_plan=FeatureTier.DISABLED,
            calculated_fields=FeatureTier.DISABLED,
            custom_expressions=FeatureTier.DISABLED,
            schema_tools=FeatureTier.DISABLED,
        )

    @classmethod
    def power_user(cls) -> EngineCapabilities:
        """All features enabled as standard or advanced."""
        return cls()

    @classmethod
    def full(cls) -> EngineCapabilities:
        """All features enabled and elevated to standard tier."""
        return cls(
            ctes=FeatureTier.STANDARD,
            window_functions=FeatureTier.STANDARD,
            analytical_grouping=FeatureTier.STANDARD,
            vector_search=FeatureTier.STANDARD,
            raw_sql=FeatureTier.STANDARD,
            query_plan=FeatureTier.STANDARD,
            calculated_fields=FeatureTier.STANDARD,
            custom_expressions=FeatureTier.STANDARD,
            schema_tools=FeatureTier.STANDARD,
        )


#: Capability names a client may be told about: the engine's own feature flags.
_KNOWN_FEATURES: tuple[str, ...] = tuple(
    f.name for f in fields(EngineCapabilities) if f.name != "custom_overrides"
)


def disabled_feature_message(
    exc: DisabledFeatureError, capabilities: EngineCapabilities | None = None
) -> str:
    """The text a client may see for a disabled feature.

    Built from the feature name **only when it is one the engine defines** (its flags, plus the
    integrator's ``custom_overrides`` of ``capabilities``), never from the exception's own string.
    The wording is identical to the exception's default message, but a name that is not on that
    list (or a custom message) cannot put arbitrary text in front of a client; the full exception
    stays available server-side as ``__cause__``. Integrations (FastAPI, Django) use this instead
    of ``str(exc)``.
    """
    allowed = list(_KNOWN_FEATURES)
    if capabilities is not None:
        allowed.extend(capabilities.custom_overrides)
    for name in allowed:
        if name == exc.feature_name:
            return (
                f"Feature '{name}' is disabled in the active engine capabilities. "
                f"Enable '{name}' in EngineCapabilities or select a capability preset "
                "that permits it."
            )
    return "A feature used by this query is disabled in the active engine capabilities."
