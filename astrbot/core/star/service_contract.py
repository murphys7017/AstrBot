from __future__ import annotations

import inspect
import keyword
import re
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import Protocol, TypeVar

_SERVICE_NAME = re.compile(r"[a-z][a-z0-9]*(?:-[a-z0-9]+)*")
_SERVICE_ID_ATTR = "__astrbot_service_id__"
_REQUIREMENTS_ATTR = "__astrbot_service_requirements__"

ContractT = TypeVar("ContractT")
ComponentT = TypeVar("ComponentT")


@dataclass(frozen=True, slots=True)
class ServiceRequirement:
    """A service and the component field that receives its handle."""

    field: str
    plugin_id: str
    service_id: str


def requires_services(
    requirements: Sequence[ServiceRequirement],
) -> Callable[[type[ComponentT]], type[ComponentT]]:
    """Declare services required by a component attached during initialization."""
    declared = tuple(requirements)
    if not declared:
        raise ValueError("Declare at least one service requirement")

    for requirement in declared:
        if (
            not requirement.field.isidentifier()
            or keyword.iskeyword(requirement.field)
            or requirement.field.startswith("__")
        ):
            raise ValueError(f"Invalid service field: {requirement.field!r}")

        parts = requirement.plugin_id.split("/")
        if (
            len(parts) != 2
            or any(
                not part
                or part != part.strip()
                or not part.isprintable()
                or "/" in part
                or ":" in part
                for part in parts
            )
        ):
            raise ValueError(f"Invalid plugin ID: {requirement.plugin_id!r}")

        if not _SERVICE_NAME.fullmatch(requirement.service_id):
            raise ValueError(f"Invalid service name: {requirement.service_id!r}")

    def decorate(component: type[ComponentT]) -> type[ComponentT]:
        combined = (*component_requirements(component), *declared)
        if len({item.field for item in combined}) != len(combined):
            raise ValueError("Each required service must use a distinct field")
        setattr(component, _REQUIREMENTS_ATTR, combined)
        return component

    return decorate


def component_requirements(component: type) -> tuple[ServiceRequirement, ...]:
    return getattr(component, _REQUIREMENTS_ATTR, ())


def service_contract(
    service_id: str,
) -> Callable[[type[ContractT]], type[ContractT]]:
    """Mark a Protocol as a plugin service contract."""
    if not _SERVICE_NAME.fullmatch(service_id):
        raise ValueError(f"Invalid service name: {service_id!r}")

    def decorate(contract: type[ContractT]) -> type[ContractT]:
        if Protocol not in contract.__bases__ or _SERVICE_ID_ATTR in vars(contract):
            raise ValueError(
                "Declare a service on a class inheriting directly from Protocol"
            )

        methods = [
            (name, method)
            for name, method in vars(contract).items()
            if not name.startswith("_")
        ]
        if (
            not methods
            or any(not inspect.iscoroutinefunction(method) for _, method in methods)
            or any(
                not name.startswith("_")
                for name in getattr(contract, "__annotations__", {})
            )
        ):
            raise ValueError(
                "A service protocol must declare only public async methods"
            )

        setattr(contract, _SERVICE_ID_ATTR, service_id)
        return contract

    return decorate


def declared_service_id(contract: type) -> str:
    service_id = vars(contract).get(_SERVICE_ID_ATTR)
    if not isinstance(service_id, str):
        raise ValueError(
            "Pass the protocol decorated with @service_contract to provide()"
        )
    return service_id
