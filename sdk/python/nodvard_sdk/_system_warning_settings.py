"""Gemeinsame Prüfung der Messwertregeln und Temperaturgrenzen."""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

Metric = Literal["cpu", "load", "ram", "swap"]
TEMP_LIMIT_MIN, TEMP_LIMIT_MAX = 40, 110


class AlarmRule(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    enabled: bool = True
    threshold: int = Field(ge=1, le=1000)
    duration_min: int = Field(ge=1, le=1440)
    severity: Literal["info", "warning", "critical"] = "warning"
    recovery: int = Field(ge=0, le=999)

    @model_validator(mode="after")
    def check_recovery(self) -> AlarmRule:
        if self.recovery >= self.threshold:
            raise ValueError("Die Entwarnungsgrenze muss unter der Alarmgrenze liegen.")
        return self


class AlarmRulesIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    rules: dict[Metric, AlarmRule] | None = Field(...)

    @model_validator(mode="after")
    def check_percent(self) -> AlarmRulesIn:
        for metric, rule in (self.rules or {}).items():
            if metric != "load" and rule.threshold > 100:
                raise ValueError("Für CPU, RAM und Swap sind höchstens 100 % möglich.")
        return self


def valid_temp_limit(value: object) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and TEMP_LIMIT_MIN <= value <= TEMP_LIMIT_MAX
