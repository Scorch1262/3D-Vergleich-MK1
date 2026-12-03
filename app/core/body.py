"""Koerpervergleich: beide Objekte werden als Volumenkoerper auf einem gemeinsamen
Voxelgitter dargestellt. Die Uebereinstimmung wird damit ueber den Koerper bestimmt und
haengt nicht davon ab, wo die einzelnen Scanpunkte zufaellig liegen.

Vorgehen je Objekt (Netz und Punktwolke gleich):
1. Oberflaeche dicht abtasten (Netz) bzw. Punkte nehmen (Wolke) -> Huellen-Voxel
2. Huelle um 1 Voxel aufdicken (schliesst kleine Scanluecken)
3. Aussenraum per Flutfuellung vom Gitterrand bestimmen -> Innenraum
4. Huellen-Voxel ueber die lokale Flaechennormale innen/aussen zuordnen
   (Normalen werden dabei am Aussenraum ausgerichtet)
Ist kein Innenraum vorhanden (Teil-Scan, offene Flaeche), gilt das Objekt als
"nicht geschlossen" – dann gibt es keinen Volumenvergleich.
"""
from __future__ import annotations

from dataclasses import dataclass

import numpy as np
from scipy import ndimage
from scipy.spatial import cKDTree

from .geometry import Geometry

GRID = {"Schnell": 160, "Normal": 256, "Genau": 384}

_S6 = ndimage.generate_binary_structure(3, 1)


@dataclass
class BodyGrid:
    origin: np.ndarray
    vox: float
    dims: tuple


@dataclass
class BodyInfo:
    closed: bool
    solid: np.ndarray | None      # bool-Gitter
    volume: float
    note: str = ""


def make_grid(a: Geometry, b: Geometry, n_max: int, spacing_hint: float) -> BodyGrid:
    lo = np.minimum(a.bounds()[0], b.bounds()[0])
    hi = np.maximum(a.bounds()[1], b.bounds()[1])
    ext = hi - lo
    vox = max(float(ext.max()) / n_max, spacing_hint, 1e-9)
    pad = vox * 3
    lo = lo - pad
    dims = tuple(int(x) for x in np.ceil((ext + 2 * pad) / vox).astype(int) + 1)
    return BodyGrid(lo, vox, dims)


def _surface_points(geo: Geometry, grid: BodyGrid, rng):
    """Punkte + Normalen, die die Oberflaeche lueckenlos im Gitter abdecken."""
    if geo.is_mesh:
        area = float(geo.face_areas().sum()) * float(np.linalg.det(geo.transform[:3, :3])) ** (2 / 3)
        n = int(np.clip(area / (0.45 * grid.vox) ** 2, 20_000, 6_000_000))
        return geo.sample_with_normals(n, rng, True)
    pts = geo.points
    return pts, geo.cloud_normals()


def _voxel_index(p, grid: BodyGrid):
    idx = np.floor((p - grid.origin) / grid.vox).astype(np.int64)
    for k in range(3):
        np.clip(idx[:, k], 0, grid.dims[k] - 1, out=idx[:, k])
    return idx


def _exterior(shell: np.ndarray) -> np.ndarray:
    """Alle freien Voxel, die mit dem Gitterrand verbunden sind."""
    lab, _ = ndimage.label(~shell, structure=_S6)
    border = np.unique(np.concatenate([
        lab[0].ravel(), lab[-1].ravel(), lab[:, 0].ravel(), lab[:, -1].ravel(),
        lab[:, :, 0].ravel(), lab[:, :, -1].ravel()]))
    border = border[border > 0]
    return np.isin(lab, border)


def voxelize(geo: Geometry, grid: BodyGrid, rng) -> BodyInfo:
    pts, nrm = _surface_points(geo, grid, rng)
    raw = np.zeros(grid.dims, bool)
    idx = _voxel_index(pts, grid)
    raw[idx[:, 0], idx[:, 1], idx[:, 2]] = True

    # Huelle aufdicken, bis sie dicht ist (Punktwolken haben zufaellige Luecken).
    # Geschlossen = es gibt Innenraum UND fast jede Flaechenstelle hat Aussenraum nur auf
    # einer Seite (bei offenen Flaechen/Teil-Scans liegt auf beiden Seiten Aussenraum).
    closed = False
    two_sided = 1.0
    for it in ((1,) if geo.is_mesh else (1, 2)):
        shell = ndimage.binary_dilation(raw, structure=_S6, iterations=it)
        exterior = _exterior(shell)
        interior = ~shell & ~exterior
        if int(np.count_nonzero(interior)) == 0:
            continue
        both = np.zeros(len(pts), bool)
        ext_any = np.zeros(len(pts), bool)
        for f in (it + 1.0, it + 2.5):
            op = _voxel_index(pts + nrm * f * grid.vox, grid)
            om = _voxel_index(pts - nrm * f * grid.vox, grid)
            ep = exterior[op[:, 0], op[:, 1], op[:, 2]]
            em = exterior[om[:, 0], om[:, 1], om[:, 2]]
            both |= ep & em
            ext_any |= ep | em
        two_sided = float(np.count_nonzero(both)) / max(1, int(np.count_nonzero(ext_any)))
        if two_sided < 0.05:
            closed = True
            break
    del raw
    if not closed:
        return BodyInfo(False, None, 0.0, "nicht geschlossen (Teil-Scan / offene Fläche)")

    # Normalen am Aussenraum ausrichten (robust gegen gekippte STL-Normalen / Wolken-Normalen)
    flip = np.zeros(len(pts), bool)
    for f in (1.5, 2.5, 3.5, 5.0):
        step = f * grid.vox
        op = _voxel_index(pts + nrm * step, grid)
        om = _voxel_index(pts - nrm * step, grid)
        ext_p = exterior[op[:, 0], op[:, 1], op[:, 2]]
        ext_m = exterior[om[:, 0], om[:, 1], om[:, 2]]
        decided = ext_p ^ ext_m
        new = decided & ~flip & ext_m
        flip |= new
        if decided.all():
            break
    nrm = nrm.copy()
    nrm[flip] *= -1
    if not geo.is_mesh:
        geo.set_cloud_normal_signs(np.where(flip, -1.0, 1.0))

    # Huellen-Voxel ueber die naechste Flaeche innen/aussen einordnen
    sidx = np.argwhere(shell)
    centers = grid.origin + (sidx + 0.5) * grid.vox
    _, nn = cKDTree(pts).query(centers, workers=-1)
    outside = np.einsum("ij,ij->i", centers - pts[nn], nrm[nn]) >= 0
    # Nur "aussen"-Voxel, die mit dem Aussenraum verbunden sind, sind wirklich aussen.
    # So bleiben innenliegende Flaechen (ueberlappende Teilkoerper, Scanrauschen) Material.
    cand = exterior.copy()
    cand[sidx[outside, 0], sidx[outside, 1], sidx[outside, 2]] = True
    lab, _ = ndimage.label(cand, structure=_S6)
    ext_labels = np.unique(lab[exterior])
    ext_labels = ext_labels[ext_labels > 0]
    outside_all = np.isin(lab, ext_labels)
    del lab, cand
    solid = ~outside_all
    vol = float(np.count_nonzero(solid)) * grid.vox ** 3
    return BodyInfo(True, solid, vol)


@dataclass
class BodyResult:
    available: bool
    note: str
    vox: float = 0.0
    vol_a: float = 0.0
    vol_b: float = 0.0
    vol_inter: float = 0.0
    vol_union: float = 0.0
    gap: np.ndarray | None = None     # Spaltbreite je Voxel der Volumendifferenz
    gap_sign: np.ndarray | None = None  # +1 = nur in B (Ueberschuss), -1 = nur in A (fehlt)

    @property
    def iou(self) -> float:
        """Volumen-Ueberdeckung |A∩B| / |A∪B| in Prozent. Differenzvoxel, an denen die beiden
        Oberflaechen weniger als einen Viertel-Voxel auseinanderliegen, sind Rasterfehler und
        werden nicht gezaehlt."""
        if not self.available or self.vol_union <= 0:
            return 0.0
        return self.match(0.25 * self.vox)

    def match(self, tol: float) -> float:
        """Koerperuebereinstimmung: Anteil des Gesamtvolumens (A ∪ B), der nicht um mehr
        als die Toleranz abweicht. Duenne Differenzschichten innerhalb der Toleranz zaehlen
        als uebereinstimmend."""
        if not self.available or self.vol_union <= 0:
            return 0.0
        bad = float(np.count_nonzero(self.gap > tol)) * self.vox ** 3
        return max(0.0, 100.0 * (1.0 - bad / self.vol_union))

    def excess(self, tol: float):
        """(Ueberschuss B, Fehlmenge B) ausserhalb der Toleranz als Volumen."""
        if not self.available:
            return 0.0, 0.0
        v = self.vox ** 3
        bad = self.gap > tol
        return float(np.count_nonzero(bad & (self.gap_sign > 0))) * v, \
            float(np.count_nonzero(bad & (self.gap_sign < 0))) * v


def compare_bodies(a: Geometry, b: Geometry, quality: str, progress=None):
    """Baut beide Koerper auf und liefert (BodyResult ohne Spaltbreiten, Mittelpunkte der
    Differenzvoxel). Die Spaltbreiten werden danach mit `finish_gap` gesetzt – so koennen die
    teuren Abstandsabfragen mit den uebrigen Abfragen gebuendelt werden."""
    def prog(v, t):
        if progress:
            progress(v, t)

    rng = np.random.default_rng(7)
    hint = 0.0
    for g in (a, b):
        if not g.is_mesh:
            hint = max(hint, 1.5 * g.point_spacing())
    grid = make_grid(a, b, GRID.get(quality, 256), hint)
    prog(0, "Körper A aufbauen")
    ba = voxelize(a, grid, rng)
    prog(1, "Körper B aufbauen")
    bb = voxelize(b, grid, rng)
    if not (ba.closed and bb.closed):
        which = " und ".join(s for s, x in (("A", ba), ("B", bb)) if not x.closed)
        return BodyResult(False, f"{which} nicht geschlossen (Teil-Scan / offene Fläche) – "
                                 f"Übereinstimmung über die Oberfläche bestimmt.", grid.vox), np.zeros((0, 3))
    prog(2, "Volumendifferenz bestimmen")
    sa, sb = ba.solid, bb.solid
    v = grid.vox ** 3
    inter = float(np.count_nonzero(sa & sb)) * v
    union = float(np.count_nonzero(sa | sb)) * v
    ib = np.argwhere(sb & ~sa)
    ia = np.argwhere(sa & ~sb)
    idx = np.vstack([ib, ia])
    sign = np.concatenate([np.ones(len(ib)), -np.ones(len(ia))])
    centers = grid.origin + (idx + 0.5) * grid.vox
    res = BodyResult(True, "", grid.vox, ba.volume, bb.volume, inter, union, np.zeros(len(idx)), sign)
    return res, centers


def finish_gap(res: BodyResult, sd_a: np.ndarray, sd_b: np.ndarray):
    """Lokaler Abstand der beiden Oberflaechen je Differenzvoxel. Bei deckungsgleichen
    Flaechen ~0 (auch wenn ein Randvoxel durch die Rasterung unterschiedlich eingeordnet
    wurde), bei echter Abweichung = Dicke der Differenzschicht."""
    if res.available:
        res.gap = np.abs(sd_a - sd_b)
