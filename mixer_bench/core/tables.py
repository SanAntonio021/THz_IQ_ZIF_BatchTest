"""Loss and LO drive tables with explicit range coverage."""

from __future__ import annotations

import csv
import math
from dataclasses import dataclass

import numpy as np


@dataclass
class LossTable:
    points: list[tuple[float, float]]

    def __post_init__(self):
        cleaned = []
        for frequency, loss in self.points:
            frequency, loss = float(frequency), float(loss)
            if math.isfinite(frequency) and math.isfinite(loss):
                cleaned.append((frequency, loss))
        cleaned.sort(key=lambda point: point[0])
        self.points = cleaned
        self.f = np.asarray([point[0] for point in cleaned], dtype=float)
        self.v = np.asarray([point[1] for point in cleaned], dtype=float)

    @property
    def fmin(self):
        return float(self.f[0]) if self.f.size else math.nan

    @property
    def fmax(self):
        return float(self.f[-1]) if self.f.size else math.nan

    def covers(self, frequency):
        return not self.f.size or self.fmin <= float(frequency) <= self.fmax

    def __call__(self, frequency):
        if not self.f.size:
            return 0.0
        if not self.covers(frequency):
            return math.nan
        return float(np.interp(float(frequency), self.f, self.v))


def load_loss_table(path):
    points = []
    with open(path, newline="", encoding="utf-8-sig") as stream:
        for row in csv.reader(stream):
            try:
                frequency, loss = float(row[0]), float(row[1])
            except (ValueError, IndexError):
                continue
            points.append((frequency, loss))
    if not points:
        raise ValueError(f"线损文件没有有效数据：{path}")
    table = LossTable(points)
    if not table.points:
        raise ValueError(f"线损文件没有有限数值数据：{path}")
    return table


class DriveTable:
    def __init__(self, rows):
        parsed = []
        for row in rows:
            if len(row) >= 4:
                parsed.append(tuple(float(value) for value in row[:4]))
            elif len(row) == 3:
                parsed.append((float(row[0]), float(row[1]), float(row[0]), float(row[2])))
            else:
                raise ValueError("驱动表每行需要 3 列或 4 列")
        if any(not all(math.isfinite(value) for value in row) for row in parsed):
            raise ValueError("驱动表必须全部为有限数值")
        self.rows = sorted(parsed)
        self.f_tx = np.asarray([row[0] for row in self.rows], dtype=float)
        self.tx = np.asarray([row[1] for row in self.rows], dtype=float)
        rx_rows = sorted(self.rows, key=lambda row: row[2])
        self.f_rx = np.asarray([row[2] for row in rx_rows], dtype=float)
        self.rx = np.asarray([row[3] for row in rx_rows], dtype=float)

    def tx_power(self, frequency):
        return float(np.interp(frequency, self.f_tx, self.tx)) if self.f_tx.size else 3.0

    def rx_power(self, frequency):
        return float(np.interp(frequency, self.f_rx, self.rx)) if self.f_rx.size else 3.0

    def covers(self, f_tx, f_rx):
        return not self.rows or (
            self.f_tx[0] <= f_tx <= self.f_tx[-1] and self.f_rx[0] <= f_rx <= self.f_rx[-1]
        )


def check_loss_coverage(table, frequencies):
    return [float(frequency) for frequency in frequencies if not table.covers(frequency)]
