"""Seiten und Aktionen der Oberfläche, nach Bereichen. Jedes Modul hat `register(app, ctx)`."""


def areas() -> tuple:
    """Bereichsmodule in der Reihenfolge, in der ihre Seiten an die App gehängt werden."""
    from app.routes import contracts, documents, invoices, paperless, receipts, system

    return documents, invoices, contracts, receipts, paperless, system
