"""The client Excel workbook.

`ooxml` changes cells in an `.xlsx` without disturbing the parts it is not
changing. `model` says which cell each Ramos figure belongs in, and what a cell
says when Ramos does not have the figure. Neither touches a database; the
orchestration is `ramos.pipeline.export`.
"""

from ramos.export import model, ooxml

__all__ = ["model", "ooxml"]
