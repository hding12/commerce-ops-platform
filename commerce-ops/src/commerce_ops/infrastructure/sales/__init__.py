"""Bounded, GET-only sales reads from Mercado Libre."""

from .mercado_reader import MercadoSalesReader, MercadoSalesReaderError

__all__ = ["MercadoSalesReader", "MercadoSalesReaderError"]
