"""Code-registered reference tools and their disabled-source behavior."""
from collections.abc import Collection
from dataclasses import replace
from types import MappingProxyType
from typing import NamedTuple

from adapters.sources import declaration_elements, hs_lookup, regulatory_lookup, tax_lookup

from .reference_bundle import ReferenceBundle

class ReferenceTool(NamedTuple):
    label: str
    source_field: str
    store_field: str | None = None
    source_class: type | None = None
    unavailable_error: type[Exception] | None = None


TOOLS = MappingProxyType({
    "tariff": ReferenceTool("税则查询", "hs_source", "tariff_store",
                            hs_lookup.HsLookupSource, hs_lookup.TariffStoreNotConfigured),
    "elements": ReferenceTool("申报要素核对", "elements_source", "elements_store",
                               declaration_elements.DeclarationElementsSource, declaration_elements.ElementStoreNotConfigured),
    "tax": ReferenceTool("退税查询", "tax_source", "tax_rate_store",
                         tax_lookup.TaxRateSource, tax_lookup.SourceStoreNotConfigured),
    "regulatory": ReferenceTool("监管条件核查", "regulatory_source", "regulatory_store",
                                regulatory_lookup.RegulatorySource, regulatory_lookup.SourceStoreNotConfigured),
    "commentary": ReferenceTool("品目注释查询", "commentary_source", "commentary_store"),
    "history": ReferenceTool("历史参考检索", "history_source"),
})


class _DisabledStore:
    def __init__(self, label, error_class):
        self.label = label
        self.error_class = error_class

    def load(self):
        raise self.error_class(f"当前 Profile 未启用{self.label}")


def restrict_tools(bundle: ReferenceBundle, enabled: Collection[str]) -> ReferenceBundle:
    if not set(enabled) <= TOOLS.keys():
        raise ValueError("Profile 包含未登记工具")
    changes = {}
    for name, tool in TOOLS.items():
        if name in enabled:
            continue
        store = _DisabledStore(tool.label, tool.unavailable_error) if tool.unavailable_error else None
        changes[tool.source_field] = tool.source_class(store) if tool.source_class else None
        if tool.store_field:
            changes[tool.store_field] = store
    return replace(bundle, **changes)
