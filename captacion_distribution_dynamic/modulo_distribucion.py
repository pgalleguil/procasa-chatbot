"""Facade for the local HTML backend. Does not expose HTTP routes or write directly.
The host must authenticate administrators, bind tokens to sessions and inject the
canonical distributor and enabled portal adapters. Default is manual only.
"""
from .catalogo_lotes import BatchCatalog, executive_coverage


class DistributionModule:
    def __init__(self, db, bridges, canonical_is_agent, manifest_resolver=None):
        self.db=db
        self.bridges=dict(bridges)
        if any(p!=b.portal for p,b in self.bridges.items()):
            raise ValueError('Configuración de portal incoherente')
        self.catalog=BatchCatalog(db,enabled_portals=self.bridges,manifest_resolver=manifest_resolver)
        self.canonical_is_agent=canonical_is_agent

    def executives(self):
        return executive_coverage(self.db,self.canonical_is_agent)

    def recent_batches(self, portal, days=14):
        return self.catalog.discover(portal,days=days)

    def preview(self, portal, batches, *, days=14, target_executive_id=None, **kwargs):
        scope=self.catalog.resolve(portal,batches,days=days)
        if target_executive_id is not None and str(target_executive_id) not in {a['id'] for a in self.executives()['executives']}:
            raise ValueError('Ejecutivo no elegible en el padrón actual')
        if not scope['ids']:
            return {'scope':scope,'plan':[],'token':None,'reason':'SIN_IDS_CONCILIADOS'}
        if not self.bridges[portal].canonical_cap_supported:
            raise RuntimeError('Integrar primero el límite por ejecutivo en el distribuidor canónico')
        result=self.bridges[portal].preview(
            scope['ids'], target_executive_id=target_executive_id,
            batches=sorted({str(value) for value in batches}), **kwargs
        )
        return dict(result,scope=scope)

    def confirm(self, portal, token):
        # host must authenticate and validate token ownership before invocation
        return self.bridges[self.catalog._portal(portal)].confirm(token)
