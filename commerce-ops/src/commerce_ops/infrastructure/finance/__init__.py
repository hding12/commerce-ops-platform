"""Read-only Mercado Libre financial source gateway."""

from .mercado_reader import MercadoFinanceReader, MercadoFinanceReaderError

__all__ = ["MercadoFinanceReader", "MercadoFinanceReaderError"]
