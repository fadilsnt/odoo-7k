# -*- coding: utf-8 -*-
import logging
import re
from collections import defaultdict
from datetime import datetime, time, timedelta

import pytz

from odoo import models
from odoo.exceptions import UserError

from .inventory_laporan_hari_pengganti_tonase_base_xlsx import (
    _enable_autofit,
    format_tanggal_indonesia,
)
from .inventory_laporan_hari_pengganti_xlsx import KETERANGAN_PREFIXES

_logger = logging.getLogger(__name__)

TRANSIT_KEYWORD = 'transit'
# Kata yang diabaikan saat mencocokkan nama gudang: 'GUDANG BANJAR' = 'BANJAR'
GENERIC_WAREHOUSE_WORDS = {TRANSIT_KEYWORD.upper(), 'GUDANG', 'CABANG'}
MOVE_STATES = ['waiting', 'confirmed', 'partially_available', 'assigned', 'done']
BOX_CATEGORIES = ('EXPORT', 'FUEL')
BOX_EXCLUDED_NAMES = ('SCRAP', 'FUEL JUMBO BAG')
SIDE_SECTIONS = (('LOKAL', 'LOKAL'), ('SCRAP', 'FUEL'), ('AVALAN', 'AVALAN'))
# Kategori yang qty-nya dihitung per satuan kemasan transaksi (mis. KRG 20 KG)
PACK_CATEGORIES = BOX_CATEGORIES + ('LOKAL', 'AVALAN')
BAHAN_PARENT_CATEGORIES = ('BAHAN PENOLONG', 'BAHAN PACKING')
# Urutan kategori pada tabel STOK TITIPAN
TITIPAN_ORDER = ('EXPORT', 'FUEL', 'LOKAL', 'SCRAP', 'AVALAN')
FONT_SIZE = 16
RIGHT_COL = 12  # kolom awal blok kanan (tabel stok per box)


def _utc_naive(local_dt, tz):
    return tz.localize(local_dt).astimezone(pytz.UTC).replace(tzinfo=None)


class InventoryLaporanStokTransitXlsx(models.AbstractModel):
    _name = 'report.hd_inventory_custom.inventory_laporan_stok_transit_xlsx'
    _inherit = 'report.report_xlsx.abstract'
    _description = 'Laporan Harian Stok Gudang Transit'

    # ------------------------------------------------------------------
    # Helper umum
    # ------------------------------------------------------------------
    @staticmethod
    def _is_transit(warehouse):
        return TRANSIT_KEYWORD in (warehouse.name or '').lower()

    def _get_transit_warehouses(self, warehouse_id):
        Warehouse = self.env['stock.warehouse']
        if warehouse_id:
            warehouse = Warehouse.browse(warehouse_id)
            if not self._is_transit(warehouse):
                raise UserError(
                    "Report Type 'Stok Gudang Transit' hanya untuk gudang yang "
                    "namanya mengandung kata TRANSIT. Pilih gudang transit atau "
                    "kosongkan field Warehouse."
                )
            return warehouse
        warehouses = Warehouse.search([('name', 'ilike', TRANSIT_KEYWORD)])
        if not warehouses:
            raise UserError("Tidak ada gudang yang namanya mengandung kata TRANSIT.")
        return warehouses

    @staticmethod
    def _attr_value(product, attr_name):
        for ptav in product.product_template_attribute_value_ids:
            if (ptav.attribute_id.name or '').lower() == attr_name.lower():
                return ptav
        return None

    def _grade_of(self, product):
        ptav = self._attr_value(product, 'Grade')
        return ptav.name if ptav else None

    @staticmethod
    def _is_under_category(categ, names):
        names = {n.upper() for n in names}
        while categ:
            if (categ.name or '').strip().upper() in names:
                return True
            categ = categ.parent_id
        return False

    @staticmethod
    def _fmt_dt(dt, tz):
        if not dt:
            return ''
        return pytz.UTC.localize(dt).astimezone(tz).strftime('%d/%m/%Y')

    # ------------------------------------------------------------------
    # Satuan kemasan
    # ------------------------------------------------------------------
    @staticmethod
    def _is_pack_product(product):
        return (product.categ_id.name or '').upper() in PACK_CATEGORIES

    def _normalize_packs(self, ledger):
        """Konversi transaksi eceran (berat satuan <= 1, mis. KG dari opname)
        ke satuan kemasan jika produk hanya punya satu satuan kemasan.
        """
        packs = defaultdict(dict)  # product.id -> {uom.id: uom}
        for product, _eff, _qty, uom, _partner in ledger:
            if uom.weight_per_uom_category > 1:
                packs[product.id][uom.id] = uom

        result = []
        for product, eff, qty, uom, partner in ledger:
            options = list(packs.get(product.id, {}).values())
            if (self._is_pack_product(product)
                    and uom.weight_per_uom_category <= 1 and len(options) == 1):
                qty = uom._compute_quantity(qty, options[0], round=False)
                uom = options[0]
            result.append((product, eff, qty, uom, partner))
        return result

    def _aggregate_packs(self, ledger):
        """Saldo per (produk, satuan kemasan) tanpa konversi ke satuan dasar."""
        agg = defaultdict(float)
        keys = {}
        for product, _eff, qty, uom, _partner in ledger:
            if not self._is_pack_product(product):
                continue
            keys[(product.id, uom.id)] = (product, uom)
            agg[(product.id, uom.id)] += qty
        return [
            (product, uom, round(agg[key], 4))
            for key, (product, uom) in keys.items()
        ]

    # ------------------------------------------------------------------
    # STOK TITIPAN
    # ------------------------------------------------------------------
    @staticmethod
    def _owner_name(warehouse_name):
        """Nama cabang pemilik gudang:
        'TRANSIT BANJAR', 'GUDANG BANJAR', 'BANJAR' -> 'BANJAR'.
        """
        words = re.split(r'[\s\-_]+', (warehouse_name or '').upper())
        return ' '.join(
            w for w in words if w and w not in GENERIC_WAREHOUSE_WORDS)

    def _partner_name(self, move, sign):
        """Cabang lawan transaksi. Hanya Transfer Internal yang bisa menjadi
        titipan; tipe operasi lain mengembalikan '' (stok utama).
        """
        if not self._is_internal_transfer(move):
            return ''
        if sign > 0:
            warehouse = move.location_id.warehouse_id
            if not warehouse:
                # dikirim lewat lokasi perantara (tanpa gudang): telusuri
                # move asal, lalu gudang pemilik Tipe Operasi
                warehouse = (move.move_orig_ids.location_id.warehouse_id[:1]
                             or move.picking_id.picking_type_id.warehouse_id)
        else:
            warehouse = (move.location_dest_id.warehouse_id
                         or move.move_dest_ids.location_dest_id.warehouse_id[:1])
        return self._owner_name(warehouse.name)

    def _split_titipan(self, warehouse, ledger):
        """Pisahkan ledger menjadi stok utama dan titipan per gudang pengirim.

        - Transfer Internal masuk dari gudang lain (namanya beda dengan nama setelah TRANSIT)
          menjadi titipan gudang tersebut.
        - Masuk dari gudang sendiri, supplier, opname, repack: stok utama.
        - Keluar yang dikirim balik ke gudang pemilik titipan mengurangi
          titipannya dulu. Keluar lainnya mengurangi stok utama dulu, baru
          titipan (urut abjad) bila stok utama habis.
        """
        own_name = self._owner_name(warehouse.name)
        own, titipan = [], defaultdict(list)
        # (product, uom) -> {pemilik (None = stok utama): saldo}
        balance = defaultdict(lambda: defaultdict(float))

        def add(owner, entry):
            (titipan[owner] if owner else own).append(entry)

        # urut per hari (WIB = UTC+7); dalam hari yang sama, masuk dulu
        ordered = sorted(
            self._normalize_packs(ledger),
            key=lambda e: ((e[1] + timedelta(hours=7)).date(), e[2] < 0, e[1]))
        for product, eff, qty, uom, partner in ordered:
            if not self._is_pack_product(product):
                own.append((product, eff, qty, uom, partner))
                continue
            pools = balance[(product.id, uom.id)]
            other = partner if partner and partner != own_name else None
            if qty >= 0:
                pools[other] += qty
                add(other, (product, eff, qty, uom, partner))
                continue

            need = -qty
            order = [other] if other in pools else []
            order += [None] + sorted(o for o in pools if o and o != other)
            for owner in order:
                take = min(need, max(pools.get(owner, 0.0), 0.0))
                if take > 0:
                    pools[owner] -= take
                    add(owner, (product, eff, -take, uom, partner))
                    need -= take
            if need > 1e-6:  # keluar melebihi stok tercatat: tetap di stok utama
                pools[None] -= need
                add(None, (product, eff, -need, uom, partner))
        return own, titipan

    def _titipan_category(self, product):
        if (product.name or '').upper() in BOX_EXCLUDED_NAMES:
            return 'SCRAP'
        return (product.categ_id.name or '').upper()

    def _pack_weight(self, product, uom):
        """EXPORT: berat dari atribut produk; selain itu berat satuan kemasan."""
        if (product.categ_id.name or '').upper() == 'EXPORT':
            weights = [
                ptav.product_attribute_value_id.weight_per_product_attribute or 0.0
                for ptav in product.product_template_attribute_value_ids
            ]
            weight = max(weights, default=0.0)
            if weight not in (0.0, 1.0):
                return weight
        return uom.weight_per_uom_category or 0.0

    def _titipan_rows(self, pack_stock):
        rows = []
        for product, uom, sisa in pack_stock:
            category = self._titipan_category(product)
            if not sisa or category not in TITIPAN_ORDER:
                continue
            design = product.name or ''
            grade = self._grade_of(product) if category == 'EXPORT' else None
            if grade and grade.upper() not in design.upper().split():
                design = f"{design} {grade}"
            cont_ptav = self._attr_value(product, 'CONT')
            try:
                cont_rate = float(cont_ptav.name) if cont_ptav and cont_ptav.name else 0.0
            except ValueError:
                cont_rate = 0.0
            weight = self._pack_weight(product, uom)
            box_ptav = self._attr_value(product, 'BOX')
            rows.append({
                'category': category,
                'design': design,
                'variant': box_ptav.name if box_ptav else uom.name,
                'weight': weight,
                'qty': sisa,
                'total': sisa * weight,
                'cont': sisa / cont_rate if cont_rate else 0.0,
            })

        # nama kembar (beda box/satuan) diberi keterangan box agar bisa dibedakan
        count = defaultdict(int)
        for row in rows:
            count[(row['category'], row['design'])] += 1
        for row in rows:
            if count[(row['category'], row['design'])] > 1:
                row['design'] = f"{row['design']} ({row['variant']})"
        rows.sort(key=lambda r: (
            TITIPAN_ORDER.index(r['category']), r['design'].upper(), r['weight']))
        return rows

    # ------------------------------------------------------------------
    # Aturan tanggal stok
    #   - Transfer Internal (Mutasi Masuk/Keluar) : actual_date
    #   - Penerimaan, Pengiriman, Repack, Opname, dll : scheduled_date
    #   - Move tanpa picking : date move
    # ------------------------------------------------------------------
    @staticmethod
    def _is_internal_transfer(move):
        # Repack & Opname bisa memakai picking type internal, tetapi
        # tetap mengikuti scheduled_date.
        return bool(
            move.picking_id
            and move.picking_id.picking_type_id.code == 'internal'
            and not (move.is_opname or move.opname_line_id
                     or move.repack_line_id or move.repack_output_id)
        )

    def _effective_date(self, move):
        """Tanggal move dihitung ke stok; False = belum masuk/keluar."""
        if not move.picking_id:
            return move.date
        if self._is_internal_transfer(move):
            return move.picking_id.actual_date
        return move.picking_id.scheduled_date

    # ------------------------------------------------------------------
    # Ledger stok
    # ------------------------------------------------------------------
    def _get_ledger(self, warehouse, end_utc):
        Move = self.env['stock.move']
        wh_loc_ids = self.env['stock.location'].search(
            [('id', 'child_of', warehouse.view_location_id.id)]).ids

        # Pra-filter saja; tanggal yang dipakai ditentukan _effective_date()
        base_domain = [
            ('state', 'in', MOVE_STATES),
            '|', '|',
            ('picking_id.actual_date', '<=', end_utc),
            ('picking_id.scheduled_date', '<=', end_utc),
            '&', ('picking_id', '=', False), ('date', '<=', end_utc),
        ]
        incoming = Move.search(base_domain + [
            ('location_dest_id', 'in', wh_loc_ids),
            ('location_id', 'not in', wh_loc_ids),
        ])
        outgoing = Move.search(base_domain + [
            ('location_id', 'in', wh_loc_ids),
            ('location_dest_id', 'not in', wh_loc_ids),
        ])

        ledger = []
        for sign, moves in ((1, incoming), (-1, outgoing)):
            for move in moves:
                eff = self._effective_date(move)
                if not eff or eff > end_utc:
                    continue
                qty = move.quantity if move.state == 'done' else move.product_uom_qty
                # qty tetap dalam satuan transaksi (move.product_uom)
                partner = self._partner_name(move, sign)
                ledger.append((move.product_id, eff, sign * qty, move.product_uom, partner))
        return ledger

    # ------------------------------------------------------------------
    # DALAM PERJALANAN
    # ------------------------------------------------------------------
    def _get_in_transit(self, warehouse, end_utc, tz):
        Move = self.env['stock.move']
        wh_loc_ids = self.env['stock.location'].search(
            [('id', 'child_of', warehouse.view_location_id.id)]).ids

        moves = Move.search([
            ('state', 'in', MOVE_STATES),
            ('picking_id', '!=', False),
            ('picking_id.scheduled_date', '<=', end_utc),
            '|',
            ('picking_id.actual_date', '=', False),
            ('picking_id.actual_date', '>', end_utc),
            ('location_dest_id', 'in', wh_loc_ids),
            ('location_id', 'not in', wh_loc_ids),
        ], order='etd, no_cont, id')
        # Hanya Transfer Internal: jenis lain sudah masuk tabel stok
        # berdasarkan scheduled_date, jadi tidak boleh tampil dua kali.
        moves = moves.filtered(self._is_internal_transfer)

        groups = {}  # key -> dict
        for move in moves:
            key = move.no_cont or 'MOVE-%s' % move.id
            group = groups.setdefault(key, {
                'no_cont': move.no_cont or '',
                'etd': move.etd,
                'eta': move.eta,
                'kapal': '',
                'delay': '',
                'rows': [],
            })
            # data kiri dari stock.move (ambil yang pertama terisi)
            group['etd'] = group['etd'] or move.etd
            group['eta'] = group['eta'] or move.eta
            group['kapal'] = group['kapal'] or (move.nama_kapal or '')
            group['delay'] = group['delay'] or (move.delay or '')

            tujuan = (move.location_dest_id.warehouse_id.name
                      or move.location_dest_id.display_name or '')
            ket = move.keterangan or ''

            # data kanan dari stock.move.line (fallback stock.move)
            lines = move.move_line_ids
            per_product = defaultdict(float)
            if lines:
                for line in lines:
                    per_product[line.product_id] += (
                        line.quantity if self._is_pack_product(line.product_id)
                        else line.quantity_product_uom)
            else:
                per_product[move.product_id] += (
                    move.product_uom_qty if self._is_pack_product(move.product_id)
                    else move.product_qty)

            for product, qty in per_product.items():
                group['rows'].append({
                    'design': product.name or '',
                    'grade': self._grade_of(product) or '',
                    'qty': qty,
                    'tujuan': tujuan,
                    'ket': ket,
                })

        result = []
        for group in groups.values():
            if not group['rows']:
                continue
            group['etd'] = self._fmt_dt(group['etd'], tz)
            group['eta'] = self._fmt_dt(group['eta'], tz)
            group['rows'].sort(key=lambda r: (r['design'], r['grade']))
            result.append(group)
        return result

    # ------------------------------------------------------------------
    # Data lengkap 1 gudang
    # ------------------------------------------------------------------
    def _build_data(self, warehouse, start_utc, end_utc, tz):
        ledger = self._get_ledger(warehouse, end_utc)

        # --- agregasi per produk ---
        agg = defaultdict(lambda: {'awal': 0.0, 'terima': 0.0, 'keluar': 0.0, 'sisa': 0.0})
        products = {}
        for product, eff, qty, uom, _partner in ledger:
            # Bahan penolong tetap dihitung dalam satuan dasar produk
            qty = uom._compute_quantity(qty, product.uom_id, round=False)
            products[product.id] = product
            a = agg[product.id]
            a['sisa'] += qty
            if eff < start_utc:
                a['awal'] += qty
            elif qty > 0:
                a['terima'] += qty
            else:
                a['keluar'] += -qty

        # --- BAHAN PENOLONG ---
        bahan = []
        by_categ = defaultdict(list)
        for pid, a in agg.items():
            product = products[pid]
            if not self._is_under_category(product.categ_id, BAHAN_PARENT_CATEGORIES):
                continue
            if not (a['awal'] or a['sisa'] or a['terima'] or a['keluar']):
                continue
            by_categ[product.categ_id].append((product.name or '', a))
        for categ in sorted(by_categ, key=lambda c: c.name or ''):
            is_other = any(
                k in (categ.name or '').lower() for k in ('lainnya', 'rafia'))
            bahan.append({
                'categ': categ.name,
                'is_other': is_other,
                'rows': sorted(by_categ[categ], key=lambda r: r[0]),
            })

        # stok utama dipisah dari stok titipan gudang lain
        own_ledger, titipan_ledger = self._split_titipan(warehouse, ledger)
        pack_stock = self._aggregate_packs(own_ledger)
        titipan = []
        for owner in sorted(titipan_ledger):
            rows = self._titipan_rows(self._aggregate_packs(titipan_ledger[owner]))
            if rows:
                titipan.append({'owner': owner, 'rows': rows})

        # --- BOX (EXPORT + FUEL) ---
        box_data = defaultdict(lambda: defaultdict(lambda: defaultdict(float)))
        cont_data = defaultdict(lambda: defaultdict(lambda: defaultdict(float)))
        box_weight = {}
        for product, _uom, sisa in pack_stock:
            categ_name = (product.categ_id.name or '').upper()
            if categ_name not in BOX_CATEGORIES:
                continue
            if (product.name or '').upper() in BOX_EXCLUDED_NAMES:
                continue
            if not sisa:
                continue
            box_ptav = self._attr_value(product, 'BOX')
            grade_ptav = self._attr_value(product, 'Grade')
            cont_ptav = self._attr_value(product, 'CONT')
            box = box_ptav.name if box_ptav else 'TANPA BOX'
            grade = grade_ptav.name if grade_ptav else 'FUEL'
            try:
                cont_rate = float(cont_ptav.name) if cont_ptav and cont_ptav.name else 0.0
            except ValueError:
                cont_rate = 0.0
            if box not in box_weight:
                box_weight[box] = (
                    box_ptav.product_attribute_value_id.weight_per_product_attribute
                    if box_ptav else 0.0) or 0.0
            desain = product.name
            box_data[box][desain][grade] += sisa
            if cont_rate:
                cont_data[box][desain][grade] += sisa / cont_rate

        boxes = []
        for box in sorted(box_data, key=lambda b: (box_weight.get(b, 0.0), b)):
            grade_totals = defaultdict(float)
            for grade_qty in box_data[box].values():
                for g, q in grade_qty.items():
                    grade_totals[g] += q
            grades = sorted((g for g, t in grade_totals.items() if t),
                            key=lambda g: (g == 'FUEL', g))
            if not grades:
                continue
            rows = []
            for desain in sorted(box_data[box]):
                gq = box_data[box][desain]
                if not sum(gq.get(g, 0.0) for g in grades):
                    continue
                rows.append((desain, dict(gq), dict(cont_data[box][desain])))
            if rows:
                boxes.append({'box': box, 'grades': grades, 'rows': rows})

        # --- LOKAL / SCRAP / AVALAN ---
        side = []
        for label, categ_name in SIDE_SECTIONS:
            rows = []
            for product, uom, sisa in pack_stock:
                if (product.categ_id.name or '').upper() != categ_name:
                    continue
                is_special = (product.name or '').upper() in BOX_EXCLUDED_NAMES
                if categ_name == 'FUEL' and not is_special:
                    continue  # produk FUEL biasa masuk tabel BOX
                if not sisa:
                    continue
                weight = uom.weight_per_uom_category or 0.0
                rows.append((product.name, weight, sisa, sisa * weight))
            if rows:
                side.append({'label': label, 'rows': sorted(rows, key=lambda r: (r[0], r[1]))})

        return {
            'warehouse': warehouse.name,
            'transit': self._get_in_transit(warehouse, end_utc, tz),
            'bahan': bahan,
            'boxes': boxes,
            'side': side,
            'titipan': titipan,
            'keterangan': self.env[
                'report.hd_inventory_custom.hari_pengganti_xlsx'
            ]._get_keterangan(warehouse, start_utc, end_utc, use_actual_date=True),
        }

    # ------------------------------------------------------------------
    # Render (murni layout, tanpa akses ORM)
    # ------------------------------------------------------------------
    def _render_sheet(self, workbook, sheet, data, date_label):
        fmt = self._make_formats(workbook)
        autofit = _enable_autofit(
            sheet, font_size=FONT_SIZE, skip_prefixes=KETERANGAN_PREFIXES)
        sheet.set_default_row(15.75)

        sheet.merge_range(
            0, 0, 0, RIGHT_COL + 6,
            f"STOK GUDANG {data['warehouse']}   -   TANGGAL : {date_label}", fmt['label'])

        # ============ KIRI : DALAM PERJALANAN ============
        row = 2
        sheet.merge_range(row, 0, row, 10, "DALAM PERJALANAN", fmt['label'])
        row += 1
        headers = ["No", "No. Cont", "ETD", "Nama Kapal", "ETA", "Delay",
                   "Design", "Grade", "Qty", "Tujuan", "Ket"]
        for col, title in enumerate(headers):
            sheet.write(row, col, title, fmt['header'])
        row += 1

        if not data['transit']:
            for col in range(len(headers)):
                sheet.write(row, col, "-" if col == 6 else "", fmt['text_center'])
            row += 1

        for no, group in enumerate(data['transit'], start=1):
            n = len(group['rows'])
            left = [no, group['no_cont'], group['etd'], group['kapal'],
                    group['eta'], group['delay']]
            for col, value in enumerate(left):
                if n > 1:
                    sheet.merge_range(row, col, row + n - 1, col, value, fmt['text_center'])
                else:
                    sheet.write(row, col, value, fmt['text_center'])
            for i, item in enumerate(group['rows']):
                r = row + i
                sheet.write(r, 6, item['design'], fmt['text_left'])
                sheet.write(r, 7, item['grade'], fmt['text_center'])
                sheet.write(r, 8, item['qty'] if item['qty'] else "-", fmt['num'])
                sheet.write(r, 9, item['tujuan'], fmt['text_center'])
                sheet.write(r, 10, item['ket'], fmt['text_left'])
            row += n

        # ============ KIRI : BAHAN PENOLONG ============
        row += 2
        sheet.merge_range(row, 0, row, 7, "BAHAN PENOLONG", fmt['label'])
        row += 1
        sheet.merge_range(row, 0, row, 2, "BARANG", fmt['header'])
        for col, title in ((3, "AWAL"), (4, "TERIMA"), (5, "KELUAR"), (6, "SISA"), (7, "TOTAL")):
            sheet.write(row, col, title, fmt['header'])
        row += 1
        for group in data['bahan']:
            f_num = fmt['num2'] if group['is_other'] else fmt['num']
            f_tot = fmt['num2_bold'] if group['is_other'] else fmt['num_bold']
            first = row
            total = 0.0
            for name, a in group['rows']:
                sheet.merge_range(row, 0, row, 2, name, fmt['text_left'])
                sheet.write(row, 3, a['awal'] or "-", f_num)
                sheet.write(row, 4, a['terima'] or "-", f_num)
                sheet.write(row, 5, a['keluar'] or "-", f_num)
                sheet.write(row, 6, a['sisa'] or "-", f_num)
                total += a['sisa']
                row += 1
            if row - 1 > first:
                sheet.merge_range(first, 7, row - 1, 7, total or "-", f_tot)
            else:
                sheet.write(first, 7, total or "-", f_tot)
        left_end = row

        # ============ KANAN : BOX ============
        r = 2
        col0 = RIGHT_COL
        cont_grand = 0.0
        widest = 0
        for info in data['boxes']:
            grades = info['grades']
            n = len(grades)
            widest = max(widest, n + 3)

            sheet.merge_range(r, col0, r, col0 + n + 2, info['box'], fmt['header'])
            r += 1
            sheet.write(r, col0, "DESAIN", fmt['header'])
            for i, g in enumerate(grades):
                sheet.write(r, col0 + 1 + i, g, fmt['header'])
            sheet.write(r, col0 + n + 1, "TOTAL", fmt['header'])
            sheet.write(r, col0 + n + 2, "CONT", fmt['header'])
            r += 1

            tot_g = defaultdict(float)
            cont_g = defaultdict(float)
            tot_all = cont_all = 0.0
            for desain, gq, gc in info['rows']:
                sheet.write(r, col0, desain, fmt['text_left'])
                row_total = row_cont = 0.0
                for i, g in enumerate(grades):
                    q = gq.get(g, 0.0)
                    c = gc.get(g, 0.0)
                    sheet.write(r, col0 + 1 + i, q if q else "-", fmt['num'])
                    tot_g[g] += q
                    cont_g[g] += c
                    row_total += q
                    row_cont += c
                sheet.write(r, col0 + n + 1, row_total, fmt['num'])
                sheet.write(r, col0 + n + 2, row_cont or "-", fmt['num2_bold'])
                tot_all += row_total
                cont_all += row_cont
                r += 1

            sheet.write(r, col0, "TOTAL", fmt['header'])
            sheet.write(r + 1, col0, "CONT", fmt['header'])
            for i, g in enumerate(grades):
                sheet.write(r, col0 + 1 + i, tot_g[g] or "-", fmt['num_bold'])
                sheet.write(r + 1, col0 + 1 + i, cont_g[g] or "-", fmt['num2_bold'])
            sheet.write(r, col0 + n + 1, tot_all or "-", fmt['num_bold'])
            sheet.write(r + 1, col0 + n + 1, cont_all or "-", fmt['num2_bold'])
            sheet.merge_range(r, col0 + n + 2, r + 1, col0 + n + 2,
                              cont_all or "-", fmt['num2_bold'])
            cont_grand += cont_all
            r += 3

        # ============ KANAN : LOKAL / SCRAP / AVALAN ============
        for section in data['side']:
            sheet.merge_range(r, col0, r, col0 + 3, section['label'], fmt['label'])
            r += 1
            for i, title in enumerate(("DESAIN", "BERAT", "QTY", "TOTAL")):
                sheet.write(r, col0 + i, title, fmt['header'])
            r += 1
            qty_total = grand_total = 0.0
            for name, weight, qty, total in section['rows']:
                sheet.write(r, col0, name, fmt['text_left'])
                sheet.write(r, col0 + 1, weight or "-", fmt['float'])
                sheet.write(r, col0 + 2, qty or "-", fmt['num'])
                sheet.write(r, col0 + 3, total or "-", fmt['num'])
                qty_total += qty
                grand_total += total
                r += 1
            sheet.merge_range(r, col0, r, col0 + 1, "TOTAL", fmt['header'])
            sheet.write(r, col0 + 2, qty_total or "-", fmt['num_bold'])
            sheet.write(r, col0 + 3, grand_total or "-", fmt['num_bold'])
            r += 2

        # ============ KANAN : TOTAL BOX EXPORT ============
        sheet.merge_range(r, col0, r, col0 + 1, "TOTAL BOX EXPORT", fmt['header'])
        sheet.write(r + 1, col0, "CONT", fmt['header'])
        sheet.write(r + 1, col0 + 1, cont_grand or "-", fmt['cont_total'])
        r += 3

        # ============ KANAN : STOK TITIPAN per gudang pengirim ============
        if data['titipan']:
            sheet.merge_range(r, col0, r, col0 + 4, "STOK TITIPAN", fmt['label'])
            r += 1
        for section in data['titipan']:
            sheet.merge_range(r, col0, r, col0 + 4, f"STOCK {section['owner']}", fmt['titipan'])
            r += 1
            for i, title in enumerate(("DESIGN", "BERAT", "QTY", "TOTAL", "CONT")):
                sheet.write(r, col0 + i, title, fmt['header'])
            r += 1
            total_all = cont_all = 0.0
            for item in section['rows']:
                sheet.write(r, col0, item['design'], fmt['text_left'])
                sheet.write(r, col0 + 1, item['weight'] or "-", fmt['float'])
                sheet.write(r, col0 + 2, item['qty'], fmt['num'])
                sheet.write(r, col0 + 3, item['total'] or "-", fmt['num'])
                sheet.write(r, col0 + 4, item['cont'] or "-", fmt['num2_bold'])
                total_all += item['total']
                cont_all += item['cont']
                r += 1
            sheet.write(r, col0 + 3, total_all or "-", fmt['num_bold'])
            sheet.write(r, col0 + 4, cont_all or "-", fmt['cont_total'])
            r += 2

        # ============ KANAN : KETERANGAN TEKS ============
        r = self.env[
            'report.hd_inventory_custom.hari_pengganti_xlsx'
        ]._write_keterangan(workbook, sheet, r, col0, data['keterangan'])

        for rr in range(0, max(left_end, r) + 5):
            sheet.set_row(rr, 15.75)
        autofit()

    @staticmethod
    def _make_formats(workbook):
        f = workbook.add_format
        return {
            'label': f({'bold': True, 'align': 'center', 'valign': 'vcenter'}),
            'header': f({'border': 1, 'bold': True, 'align': 'center', 'valign': 'vcenter'}),
            'text_left': f({'border': 1, 'align': 'left', 'valign': 'vcenter'}),
            'text_center': f({'border': 1, 'align': 'center', 'valign': 'vcenter'}),
            'num': f({'border': 1, 'align': 'right', 'valign': 'vcenter', 'num_format': '#,##0'}),
            'num_bold': f({'border': 1, 'bold': True, 'align': 'right', 'valign': 'vcenter', 'num_format': '#,##0'}),
            'num2': f({'border': 1, 'align': 'right', 'valign': 'vcenter', 'num_format': '#,##0.00'}),
            'num2_bold': f({'border': 1, 'bold': True, 'align': 'right', 'valign': 'vcenter', 'num_format': '#,##0.00'}),
            'float': f({'border': 1, 'align': 'right', 'valign': 'vcenter', 'num_format': '#,##0.0'}),
            'titipan': f({'bold': True, 'align': 'center', 'valign': 'vcenter', 'font_color': '#FF0000'}),
            'cont_total': f({'border': 1, 'bold': True, 'align': 'right', 'valign': 'vcenter',
                             'num_format': '#,##0.00', 'bg_color': '#FABF8F'}),
        }

    # ------------------------------------------------------------------
    # Entry point report_xlsx
    # ------------------------------------------------------------------
    def generate_xlsx_report(self, workbook, data, wizard):
        report_date = data.get('date')
        warehouses = self._get_transit_warehouses(data.get('warehouse_id'))

        tz = pytz.timezone('Asia/Jakarta')
        day = datetime.strptime(report_date, '%Y-%m-%d')
        start_utc = _utc_naive(datetime.combine(day, time.min), tz)
        end_utc = _utc_naive(datetime.combine(day, time.max), tz)
        date_label = format_tanggal_indonesia(report_date)

        # font besar mengikuti laporan harian lainnya
        orig_add_format = workbook.add_format

        def _add_format(props=None):
            props = dict(props or {})
            props.setdefault('font_size', FONT_SIZE)
            return orig_add_format(props)

        workbook.add_format = _add_format

        for warehouse in warehouses:
            sheet = workbook.add_worksheet(re.sub(r'[\[\]\:\*\?\/\\]', '-', warehouse.name)[:31])
            sheet_data = self._build_data(warehouse, start_utc, end_utc, tz)
            self._render_sheet(workbook, sheet, sheet_data, date_label)