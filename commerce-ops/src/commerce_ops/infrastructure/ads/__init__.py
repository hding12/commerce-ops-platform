"""Infraestructura de solo lectura para Mercado Libre Product Ads."""

from .mercado_reader import MercadoAdsReader, MercadoAdsReaderError

__all__ = ["MercadoAdsReader", "MercadoAdsReaderError"]
