from dataclasses import dataclass, field


@dataclass
class NormalizedPricing:
    api: dict
    doc: dict = field(default_factory=dict)
    balance: float | None = None


@dataclass
class ChannelTypeDecision:
    channel_type: int
    reason: str
    reason_label: str
    warning: str | None = None
    protocol_hint: str | None = None


@dataclass
class ManagedChannelPlan:
    origin: str
    group: str
    names: dict
    ratio: float
    key: str = field(repr=False, default="")
    modalities: dict[str, str] = field(default_factory=dict)
    channel_type: int | None = None
    channel_type_decision: ChannelTypeDecision | None = None
