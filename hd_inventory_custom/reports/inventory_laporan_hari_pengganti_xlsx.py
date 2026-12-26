from odoo import models
from datetime import datetime, time, date, timedelta
from itertools import groupby
from collections import defaultdict
from odoo.exceptions import ValidationError
from odoo.tools import html2plaintext
import re
import json
import logging
import pytz

_logger = logging.getLogger(__name__)

# Keterangan teks di bawah laporan (Laporan Export & Stok Gudang Transit)
KETERANGAN_COLORS = {
    'BONGKAR': '#C55A11',      # repack : orange
    'MENJADI': '#C55A11',
    'PENGIRIMAN': '#FF0000',   # merah
    'INTERNAL': '#FF0000',
    'OPNAME': '#2F5597',       # biru
    'CATATAN': '#548235',      # hijau
}
KETERANGAN_PREFIXES = tuple(f'{label} = ' for label in KETERANGAN_COLORS)
KETERANGAN_CATEGORIES = (
    'EXPORT', 'FUEL', 'LOKAL', 'SCRAP', 'AVALAN',
    'BAHAN PENOLONG', 'BAHAN PACKING',
)
KETERANGAN_STATES = ('waiting', 'confirmed', 'assigned', 'done')

from xlsxwriter.utility import cell_autofit_width

def _enable_autofit(sheet, min_px=20, max_px=500, padding_px=0,
                    skip_rows=(0,), skip_prefixes=(),
                    bold_factor=1.1, use_merged=True, font_size=11):
    singles = {}      # col -> lebar pixel terbesar
    merges = []       # (first_col, last_col, lebar pixel)
    state = {"in_merge": False}
    scale = font_size / 11.0   # cell_autofit_width mengukur untuk Calibri 11

    def _text_px(value, fmt):
        if value is None or value == "":
            return 0
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            nf = getattr(fmt, "num_format", "General") if fmt else "General"
            nf = nf if isinstance(nf, str) else "General"
            if "0.00" in nf:
                s = f"{value:,.2f}"
            elif "0.0" in nf:
                s = f"{value:,.1f}"
            elif "#,##0" in nf:
                s = f"{value:,.0f}"
            else:
                s = f"{value:g}"
        else:
            s = str(value)

        is_bold = fmt is not None and getattr(fmt, "bold", 0)

        def _line_px(line):
            # cell_autofit_width = lebar teks + 7 px padding tetap
            text_px = cell_autofit_width(line) - 7
            if is_bold:
                text_px *= bold_factor
            return text_px * scale + 7

        return max(_line_px(line) for line in s.split("\n"))

    def _skip(row, value):
        return row in skip_rows or (
            isinstance(value, str) and value.startswith(skip_prefixes))

    orig_write = sheet.write
    orig_merge = sheet.merge_range

    def write(row, col, *args):
        if not state["in_merge"] and isinstance(row, int) and isinstance(col, int):
            value = args[0] if args else None
            fmt = args[1] if len(args) > 1 else None
            if not _skip(row, value):
                w = _text_px(value, fmt)
                if w:
                    singles[col] = max(singles.get(col, 0), w)
        return orig_write(row, col, *args)

    def merge_range(first_row, first_col, last_row, last_col, data, fmt=None):
        if not _skip(first_row, data):
            w = _text_px(data, fmt)
            if w:
                if first_col == last_col:
                    singles[first_col] = max(singles.get(first_col, 0), w)
                elif use_merged:
                    merges.append((first_col, last_col, w))
        state["in_merge"] = True
        try:
            return orig_merge(first_row, first_col, last_row, last_col, data, fmt)
        finally:
            state["in_merge"] = False

    sheet.write = write
    sheet.merge_range = merge_range

    def apply():
        widths = {c: min(max(w + padding_px, min_px), max_px)
                  for c, w in singles.items()}

        # merged cell: tambah lebar hanya bila total kolom gabungan kurang
        for c1, c2, w in sorted(merges, key=lambda m: m[1] - m[0]):
            need = w + padding_px
            cols = range(c1, c2 + 1)
            have = sum(widths.get(c, min_px) for c in cols)
            if have < need:
                extra = (need - have) / len(cols)
                for c in cols:
                    widths[c] = min(widths.get(c, min_px) + extra, max_px)

        for c, w in widths.items():
            sheet.set_column_pixels(c, c, int(w))

    return apply

def fmt_qty(val):
    s = f"{float(val):.1f}" 
    return s.rstrip("0").rstrip(".")

def format_tanggal_indonesia(dt=None):
    hari_map = {0: "SENIN", 1: "SELASA", 2: "RABU", 3: "KAMIS", 4: "JUMAT", 5: "SABTU", 6: "MINGGU"}
    bulan_map = {1: "JANUARI", 2: "FEBRUARI", 3: "MARET", 4: "APRIL", 5: "MEI", 6: "JUNI", 
                 7: "JULI", 8: "AGUSTUS", 9: "SEPTEMBER", 10: "OKTOBER", 11: "NOVEMBER", 12: "DESEMBER"}

    if not dt:
        dt = date.today()
    elif isinstance(dt, str):
        dt = datetime.strptime(dt, "%Y-%m-%d").date()

    return "{} / {} {} {}".format(hari_map[dt.weekday()], dt.day, bulan_map[dt.month], dt.year)

def _grade_sort_key(classification, grade_order):
    if classification == "UNCLASSIFIED":
        return (1, 0, 0.0, "")

    # format classification: "<grade> (<box>)"
    grade, sep, box = classification.rpartition(" (")
    if not sep:
        grade, box = classification, ""

    m = re.search(r'\d+(?:[.,]\d+)?', box)
    box_size = float(m.group().replace(',', '.')) if m else 0.0

    return (0, grade_order.get(grade.strip(), len(grade_order)), box_size, classification)

def _uom_sort_key(uom, product):
    return ((uom or "").lower(), (product or "").lower())

def _get_oven_key(oven, prod_date):
    if not oven:
        return "NONE"

    if prod_date:
        if isinstance(prod_date, str):
            prod_date = datetime.strptime(prod_date, "%Y-%m-%d").date()
        elif isinstance(prod_date, datetime):
            prod_date = prod_date.date()

        if isinstance(prod_date, date):
            return f"{oven} ({prod_date.strftime('%d/%m')})"

    return oven

ALLOWED_PRODUCT_CATEGORIES = ['EXPORT', 'LOKAL', 'FUEL']

class InventoryLaporanHariPenggantiXlsx(models.AbstractModel):
    _name = 'report.hd_inventory_custom.hari_pengganti_xlsx'
    _inherit = 'report.report_xlsx.abstract'
    _description = 'Laporan Inventory Hari Pengganti XLSX'
    _auto = False 

    def _get_data_xlsx_report(self, report_date, warehouse_id=None):
        warehouse_filter = ""
        params = {
            'report_date': report_date,
            'allowed_categories': ALLOWED_PRODUCT_CATEGORIES,
        }
        
        if warehouse_id:
            warehouse_filter = "AND sw.id = %(warehouse_id)s"
            params['warehouse_id'] = warehouse_id

        query = f"""
            WITH base_move AS (
                SELECT
                    sw.name AS warehouse,
                    sml.oven_number AS oven,
                    sml.production_date AS production_date,
                    sml.line_packing AS line_packing,
                    sml.camp_tgl_briket AS camp_tgl_briket,
                    sml.briket_tgu AS briket_tgu,
                    sml.shift_briket AS shift_briket,
                    sml.bkr AS bkr,
                    sml.pembakar_penutup AS pembakar_penutup,
                    sml.lubang_setom AS lubang_setom,
                    sml.bongkaran AS bongkaran,
                    sml.asumsi_berat_ikat AS asumsi_berat_ikat,
                    sml.product_id,
                    SUM(sml.quantity) AS qty,
                    sml.product_uom_id
                FROM stock_move_line sml
                JOIN stock_move sm ON sml.move_id = sm.id
                JOIN stock_picking sp ON sm.picking_id = sp.id
                JOIN stock_location sl ON sl.id = sml.location_dest_id
                JOIN stock_warehouse sw
                    ON (sl.id = sw.view_location_id
                    OR sl.parent_path LIKE '%%/' || sw.view_location_id || '/%%')
                WHERE sp.scheduled_date::date = %(report_date)s
                AND sp.state IN ('confirmed', 'assigned', 'done')
                AND sm.repack_line_id IS NULL
                AND sm.repack_output_id IS NULL
                AND sm.opname_line_id IS NULL
                {warehouse_filter}
                GROUP BY 
                    sw.name,
                    sml.oven_number,
                    sml.production_date,
                    sml.line_packing,
                    sml.camp_tgl_briket,
                    sml.briket_tgu,
                    sml.shift_briket,
                    sml.bkr,
                    sml.pembakar_penutup,
                    sml.lubang_setom,
                    sml.bongkaran,
                    sml.asumsi_berat_ikat,
                    sml.product_id,
                    sml.product_uom_id
            ),

            base_data AS (
                SELECT
                    bm.warehouse,
                    bm.oven,
                    bm.production_date,
                    bm.line_packing,
                    bm.camp_tgl_briket,
                    bm.briket_tgu,
                    bm.shift_briket,
                    bm.bkr,
                    bm.pembakar_penutup,
                    bm.lubang_setom,
                    bm.bongkaran,
                    bm.asumsi_berat_ikat,
                    bm.product_id,
                    
                    pt.name->>'id_ID' AS product,
                    CASE
                        WHEN pc.name = 'EXPORT'
                             AND NULLIF(TRIM(pp.default_code), '') IS NOT NULL
                        THEN SPLIT_PART(TRIM(pp.default_code), ' ', 1)
                        ELSE pt.name->>'id_ID'
                    END AS product_code,

                    pt.is_cl AS is_cl,
                    pc.name AS product_category,
                    uu.name->>'id_ID' AS uom_category,
                    COALESCE(uu.weight_per_uom_category, 0) AS weight_per_uom_category,

                    -- tambahan
                    MAX(COALESCE(pav.weight_per_product_attribute, 0)) AS weight_per_product_attribute,
                    -- tambahan

                    MAX(CASE WHEN pa.name->>'id_ID' = 'Grade' THEN pav.name->>'id_ID' END)
                        || ' (' ||
                    MAX(CASE WHEN pa.name->>'id_ID' = 'BOX' THEN pav.name->>'id_ID' END)
                        || ')' AS classification,
                    bm.qty
                FROM base_move bm
                JOIN product_product pp ON bm.product_id = pp.id
                JOIN product_template pt ON pp.product_tmpl_id = pt.id
                LEFT JOIN product_category pc ON pt.categ_id = pc.id
                LEFT JOIN uom_uom uu ON uu.id = bm.product_uom_id
                LEFT JOIN product_variant_combination pvc ON pvc.product_product_id = pp.id
                LEFT JOIN product_template_attribute_value ptav ON ptav.id = pvc.product_template_attribute_value_id
                LEFT JOIN product_attribute pa ON pa.id = ptav.attribute_id
                LEFT JOIN product_attribute_value pav ON pav.id = ptav.product_attribute_value_id
                WHERE pc.name = ANY(%(allowed_categories)s)
                GROUP BY
                    bm.warehouse,
                    bm.oven,
                    bm.production_date,
                    bm.line_packing,
                    bm.camp_tgl_briket,
                    bm.briket_tgu,
                    bm.shift_briket,
                    bm.bkr,
                    bm.pembakar_penutup,
                    bm.lubang_setom,
                    bm.bongkaran,
                    bm.asumsi_berat_ikat,
                    bm.product_id,

                    pt.name->>'id_ID',
                    CASE
                        WHEN pc.name = 'EXPORT'
                             AND NULLIF(TRIM(pp.default_code), '') IS NOT NULL
                        THEN SPLIT_PART(TRIM(pp.default_code), ' ', 1)
                        ELSE pt.name->>'id_ID'
                    END,

                    pt.is_cl,
                    pc.name,
                    uu.name->>'id_ID',
                    uu.weight_per_uom_category,
                    bm.qty
            ),

            oven_group AS (
                SELECT
                    warehouse,
                    oven,
                    production_date,
                    line_packing,
                    camp_tgl_briket,
                    briket_tgu,
                    shift_briket,
                    bkr,
                    pembakar_penutup,
                    lubang_setom,
                    bongkaran,
                    asumsi_berat_ikat,                    
                    classification,
                    product_category,
                    uom_category,
                    weight_per_uom_category,

                    -- Tambahkan ini
                    MAX(weight_per_product_attribute) AS weight_per_product_attribute,
                    is_cl AS is_cl,
                    -- Tambahkan ini

                    json_agg(
                        json_build_object(
                            'product', product,
                            'product_code', product_code,
                            'qty', qty,
                            'weight_per_product_attribute', weight_per_product_attribute,
                            'is_cl', is_cl
                        ) ORDER BY product
                    ) AS products,


                    SUM(
                        CASE
                            WHEN product_category = 'EXPORT' THEN
                                CASE
                                    WHEN is_cl THEN qty   -- ✅ tidak dikali
                                    ELSE qty * COALESCE(weight_per_product_attribute, 0)
                                END

                            WHEN product_category IN ('LOKAL','FUEL') THEN
                                qty * COALESCE(weight_per_uom_category, 0)

                            ELSE qty
                        END
                    ) AS total_per_oven,

                    SUM(
                        CASE
                            WHEN is_cl THEN qty
                            ELSE qty * COALESCE(weight_per_uom_category, 0)
                        END
                    ) AS total_weight
                FROM base_data
                GROUP BY
                    warehouse,
                    oven,
                    production_date,
                    line_packing,
                    camp_tgl_briket,
                    briket_tgu,
                    shift_briket,
                    bkr,
                    pembakar_penutup,
                    lubang_setom,
                    bongkaran,
                    asumsi_berat_ikat,                    
                    classification,
                    product_category,
                    is_cl,
                    uom_category,
                    weight_per_uom_category
            ),


            total_per_grade_cte AS (
                SELECT
                    warehouse,
                    COALESCE(classification,'UNCLASSIFIED') AS classification,
                    SUM(total_per_oven) AS total_per_grade
                FROM oven_group
                GROUP BY warehouse, COALESCE(classification,'UNCLASSIFIED')
            ),

            warehouse_group AS (
                SELECT
                    og.warehouse,
                    json_agg(
                        json_build_object(
                            'oven', og.oven,
                            'production_date', og.production_date,
                            'line_packing', og.line_packing,
                            'camp_tgl_briket', og.camp_tgl_briket,
                            'briket_tgu', og.briket_tgu,
                            'shift_briket', og.shift_briket,
                            'bkr', og.bkr,
                            'pembakar_penutup', og.pembakar_penutup,
                            'lubang_setom', og.lubang_setom,
                            'bongkaran', og.bongkaran,
                            'asumsi_berat_ikat', og.asumsi_berat_ikat,                            
                            'classification', og.classification,
                            'product_category', og.product_category,
                            'uom_category', og.uom_category,
                            'weight_per_uom_category', og.weight_per_uom_category,

                            -- tambahan
                            'weight_per_product_attribute', og.weight_per_product_attribute,
                            -- tambahan

                            'products', og.products,
                            'total_per_oven', og.total_per_oven,
                            'total_weight', og.total_weight
                        )
                        ORDER BY og.oven
                    ) AS ovens,
                    json_object_agg(COALESCE(tpg.classification,'UNCLASSIFIED'), tpg.total_per_grade) AS total_per_grade
                FROM oven_group og
                LEFT JOIN total_per_grade_cte tpg ON og.warehouse = tpg.warehouse AND og.classification = tpg.classification
                GROUP BY og.warehouse
            )
            
            SELECT json_object_agg(
                warehouse,
                json_build_object(
                    'ovens', ovens,
                    'total_per_grade', total_per_grade
                )
            )
            FROM warehouse_group;
        """
        self.env.cr.execute(query, params)
        row = self.env.cr.fetchone()

        if row and row[0]:
            try:
                pretty_json = json.dumps(row[0], indent=2, ensure_ascii=False)
                _logger.info("Isi Querynya:\n%s", pretty_json)
            except Exception as e:
                _logger.error("Gagal mem-parse JSON dari query: %s", e)
                _logger.info("Raw query result: %s", row[0])
        else:
            _logger.info("Query mengembalikan hasil kosong.")

        return row[0] if row and row[0] else {}
    
    def _get_grade_order(self):
        self.env.cr.execute("""
            SELECT pav.name->>'id_ID'
            FROM product_attribute_value pav
            JOIN product_attribute pa ON pa.id = pav.attribute_id
            WHERE pa.name->>'id_ID' = 'Grade'
            ORDER BY pav.sequence, pav.id
        """)
        names = [(row[0] or "").strip() for row in self.env.cr.fetchall()]
        return {name: index for index, name in enumerate(names)}

    def _get_repack_data(self, start_utc, end_utc, warehouse_id=None):
        params = {
            'start_utc': start_utc,
            'end_utc': end_utc,
            'states': list(KETERANGAN_STATES),
            'categories': list(KETERANGAN_CATEGORIES),
        }

        warehouse_filter = ""
        if warehouse_id:
            warehouse_filter = "AND sw.id = %(warehouse_id)s"
            params['warehouse_id'] = warehouse_id

        query = f"""
            WITH bongkar AS (
                SELECT
                    COALESCE(pt_a.name->>'id_ID', pt_a.name->>'en_US') AS product,
                    COALESCE(g.grade, '') AS grade,
                    COALESCE(g.grade_sequence, 9999) AS grade_sequence,
                    uu.name->>'id_ID' AS uom,
                    SUM(srl.qty_a) AS qty
                FROM stock_repack_line srl
                LEFT JOIN product_product pp_a ON srl.product_a_id = pp_a.id
                LEFT JOIN product_template pt_a ON pp_a.product_tmpl_id = pt_a.id
                LEFT JOIN uom_uom uu ON pt_a.uom_id = uu.id
                LEFT JOIN LATERAL (
                    SELECT
                        MAX(COALESCE(pav.name->>'id_ID', pav.name->>'en_US')) AS grade,
                        MAX(pav.sequence) AS grade_sequence
                    FROM product_variant_combination pvc
                        JOIN product_template_attribute_value ptav ON ptav.id = pvc.product_template_attribute_value_id
                        JOIN product_attribute pa ON pa.id = ptav.attribute_id
                        JOIN product_attribute_value pav ON pav.id = ptav.product_attribute_value_id
                    WHERE pvc.product_product_id = pp_a.id
                        AND UPPER(COALESCE(pa.name->>'id_ID', pa.name->>'en_US')) = 'GRADE'
                ) g ON TRUE

                LEFT JOIN stock_picking sp ON srl.picking_id = sp.id
                LEFT JOIN stock_location sl ON sp.location_dest_id = sl.id
                LEFT JOIN stock_warehouse sw
                    ON (
                        sl.id = sw.view_location_id
                        OR sl.parent_path LIKE '%%/' || sw.view_location_id || '/%%'
                    )

                WHERE
                    sp.scheduled_date BETWEEN %(start_utc)s AND %(end_utc)s
                    AND sp.state = ANY(%(states)s)
                    AND EXISTS (
                        SELECT 1
                        FROM product_category c
                        JOIN product_category parent
                            ON c.parent_path LIKE parent.parent_path || '%%'
                        WHERE c.id = pt_a.categ_id
                            AND UPPER(TRIM(parent.name)) = ANY(%(categories)s)
                    )
                    {warehouse_filter}

                GROUP BY COALESCE(pt_a.name->>'id_ID', pt_a.name->>'en_US'), g.grade, g.grade_sequence, uu.name->>'id_ID'
            ),

            menjadi AS (
                SELECT
                    COALESCE(pt_b.name->>'id_ID', pt_b.name->>'en_US') AS product,
                    COALESCE(g.grade, '') AS grade,
                    COALESCE(g.grade_sequence, 9999) AS grade_sequence,
                    uu.name->>'id_ID' AS uom,
                    SUM(sro.qty_b) AS qty
                FROM stock_repack_output sro
                JOIN stock_repack_line srl ON sro.repack_line_id = srl.id
                LEFT JOIN product_product pp_b ON sro.product_b_id = pp_b.id
                LEFT JOIN product_template pt_b ON pp_b.product_tmpl_id = pt_b.id
                LEFT JOIN uom_uom uu ON pt_b.uom_id = uu.id
                LEFT JOIN LATERAL (
                    SELECT
                        MAX(COALESCE(pav.name->>'id_ID', pav.name->>'en_US')) AS grade,
                        MAX(pav.sequence) AS grade_sequence
                    FROM product_variant_combination pvc
                        JOIN product_template_attribute_value ptav ON ptav.id = pvc.product_template_attribute_value_id
                        JOIN product_attribute pa ON pa.id = ptav.attribute_id
                        JOIN product_attribute_value pav ON pav.id = ptav.product_attribute_value_id
                    WHERE pvc.product_product_id = pp_b.id
                        AND UPPER(COALESCE(pa.name->>'id_ID', pa.name->>'en_US')) = 'GRADE'
                ) g ON TRUE

                LEFT JOIN stock_picking sp ON srl.picking_id = sp.id
                LEFT JOIN stock_location sl ON sp.location_dest_id = sl.id
                LEFT JOIN stock_warehouse sw
                    ON (
                        sl.id = sw.view_location_id
                        OR sl.parent_path LIKE '%%/' || sw.view_location_id || '/%%'
                    )

                WHERE
                    sp.scheduled_date BETWEEN %(start_utc)s AND %(end_utc)s
                    AND sp.state = ANY(%(states)s)
                    AND EXISTS (
                        SELECT 1
                        FROM product_category c
                        JOIN product_category parent
                            ON c.parent_path LIKE parent.parent_path || '%%'
                        WHERE c.id = pt_b.categ_id
                            AND UPPER(TRIM(parent.name)) = ANY(%(categories)s)
                    )
                    {warehouse_filter}

                GROUP BY COALESCE(pt_b.name->>'id_ID', pt_b.name->>'en_US'), g.grade, g.grade_sequence, uu.name->>'id_ID'
            )

            SELECT
                'BONGKAR = ' || COALESCE(
                    (
                        SELECT string_agg(
                            (CASE
                                WHEN b.grade = '' OR UPPER(TRIM(b.product)) = UPPER(b.grade) THEN TRIM(b.product)
                                ELSE TRIM(b.product || ' ' || b.grade)
                             END)
                            || ' : '
                            || (CASE WHEN b.qty = trunc(b.qty) THEN trunc(b.qty)::bigint::text ELSE b.qty::text END)
                            || ' ' || COALESCE(b.uom, ''),
                            ', ' ORDER BY b.product, b.grade_sequence, b.grade
                        )
                        FROM bongkar b
                    ),
                    '-'
                ) AS bongkar,

                'MENJADI = ' || COALESCE(
                    (
                        SELECT string_agg(
                            (CASE
                                WHEN m.grade = '' OR UPPER(TRIM(m.product)) = UPPER(m.grade) THEN TRIM(m.product)
                                ELSE TRIM(m.product || ' ' || m.grade)
                             END)
                            || ' : '
                            || (CASE WHEN m.qty = trunc(m.qty) THEN trunc(m.qty)::bigint::text ELSE m.qty::text END)
                            || ' ' || COALESCE(m.uom, ''),
                            ', ' ORDER BY m.product, m.grade_sequence, m.grade
                        )
                        FROM menjadi m
                    ),
                    '-'
                ) AS menjadi;
        """

        self.env.cr.execute(query, params)
        return self.env.cr.fetchall()

    # ------------------------------------------------------------------
    # KETERANGAN TEKS
    # ------------------------------------------------------------------
    @staticmethod
    def _is_keterangan_product(product):
        if (product.name or '').strip().upper() == 'SCRAP':
            return True
        categ = product.categ_id
        while categ:
            if (categ.name or '').strip().upper() in KETERANGAN_CATEGORIES:
                return True
            categ = categ.parent_id
        return False

    @staticmethod
    def _keterangan_label(product):
        name = (product.name or '').strip()
        for ptav in product.product_template_attribute_value_ids:
            if (ptav.attribute_id.name or '').upper() == 'GRADE':
                grade = (ptav.name or '').strip()
                if grade and grade.upper() != name.upper():
                    return f"{name} {grade}"
        return name

    @staticmethod
    def _keterangan_qty(qty):
        qty = round(qty, 2)
        return str(int(qty)) if qty == int(qty) else str(qty)

    def _get_keterangan(self, warehouse, start_utc, end_utc, use_actual_date=False):
        """Baris keterangan [(label, teks)] 1 gudang pada rentang tanggal.

        use_actual_date: Transfer Internal difilter memakai actual_date
        (aturan Stok Gudang Transit), selain itu scheduled_date.
        """
        lines = []

        repack = self._get_repack_data(start_utc, end_utc, warehouse.id)
        for text in (repack[0] if repack else ()):
            label, value = text.split(' = ', 1)
            if value != '-':
                lines.append((label, text))

        wh_locs = set(self.env['stock.location'].search(
            [('id', 'child_of', warehouse.view_location_id.id)]).ids)
        date_domain = [
            '&', ('scheduled_date', '>=', start_utc), ('scheduled_date', '<=', end_utc),
        ]
        if use_actual_date:
            date_domain = ['|'] + date_domain + [
                '&', ('actual_date', '>=', start_utc), ('actual_date', '<=', end_utc),
            ]
        pickings = self.env['stock.picking'].search(
            [('state', 'in', KETERANGAN_STATES)] + date_domain, order='id')

        shipped = {'PENGIRIMAN': defaultdict(float), 'INTERNAL': defaultdict(float)}
        opname = []
        notes = []

        for picking in pickings:
            code = picking.picking_type_id.code
            scheduled = picking.scheduled_date
            in_scheduled = bool(scheduled) and start_utc <= scheduled <= end_utc

            move_date = scheduled
            if use_actual_date and code == 'internal':
                move_date = picking.actual_date
            in_move_date = bool(move_date) and start_utc <= move_date <= end_utc

            touches_wh = (
                picking.picking_type_id.warehouse_id == warehouse
                or picking.location_id.id in wh_locs
                or picking.location_dest_id.id in wh_locs
            )

            # Pengiriman & Transfer Internal: barang keluar dari gudang ini
            if in_move_date and code in ('outgoing', 'internal'):
                label = 'PENGIRIMAN' if code == 'outgoing' else 'INTERNAL'
                for move in picking.move_ids:
                    if (move.state == 'cancel' or move.is_consume
                            or move.is_opname or move.opname_line_id
                            or move.repack_line_id or move.repack_output_id):
                        continue
                    if move.location_id.id not in wh_locs:
                        continue
                    if code == 'internal' and move.location_dest_id.id in wh_locs:
                        continue
                    if not self._is_keterangan_product(move.product_id):
                        continue
                    qty = move.quantity if move.state == 'done' else move.product_uom_qty
                    key = (self._keterangan_label(move.product_id),
                           move.product_uom.name or '')
                    shipped[label][key] += qty

            if not touches_wh:
                continue

            # Opname: hanya baris yang qty-nya berubah
            if in_scheduled:
                for line in picking.opname_line_ids:
                    if (not line.selisih
                            or not self._is_keterangan_product(line.product_id)):
                        continue
                    uom = line.product_uom_id.name or ''
                    opname.append(
                        f"{self._keterangan_label(line.product_id)} : "
                        f"{self._keterangan_qty(line.stock_qty)} {uom} KE "
                        f"{self._keterangan_qty(line.opname_qty)} {uom}")

            # Catatan: field note pada picking
            note_date = (use_actual_date and code == 'internal'
                         and picking.actual_date) or scheduled
            if picking.note and note_date and start_utc <= note_date <= end_utc:
                note = ' '.join(html2plaintext(picking.note).split())
                if note and note not in notes:
                    notes.append(note)

        for label, items in shipped.items():
            parts = [
                f"{name} : {self._keterangan_qty(qty)} {uom}".strip()
                for (name, uom), qty in sorted(items.items()) if qty
            ]
            if parts:
                lines.append((label, f"{label} = {', '.join(parts)}"))
        if opname:
            lines.append(('OPNAME', f"OPNAME = {', '.join(opname)}"))
        if notes:
            lines.append(('CATATAN', f"CATATAN = {', '.join(notes)}"))
        return lines

    @staticmethod
    def _write_keterangan(workbook, sheet, row, col, lines):
        formats = {}
        for label, text in lines:
            color = KETERANGAN_COLORS[label]
            if color not in formats:
                formats[color] = workbook.add_format(
                    {'align': 'left', 'valign': 'vcenter', 'font_color': color})
            sheet.write_string(row, col, text, formats[color])
            row += 1
        return row

    def generate_xlsx_report(self, workbook, data, wizard):
        report_date = data.get('date')
        warehouse_id = data.get('warehouse_id')

        grade_value_ids = data.get('grade_value_ids') or []
        grade_records = self.env['product.attribute.value'].browse(grade_value_ids)
        grade_names = [rec.name for rec in grade_records if rec.exists()]
        is_kotak = bool(data.get('is_kotak'))
        entry_total_oven = data.get('total_oven')
        average_by_grade = bool(data.get('average_by_grade'))

        # === NORMALISASI WAREHOUSE ===
        warehouse = None
        if warehouse_id:
            if isinstance(warehouse_id, int):
                warehouse = self.env['stock.warehouse'].browse(warehouse_id)
            elif hasattr(warehouse_id, 'id'):  
                warehouse = warehouse_id
            elif isinstance(warehouse_id, str) and 'stock.warehouse' in warehouse_id:
                match = re.search(r'\((\d+),?\)', warehouse_id)
                if match:
                    warehouse = self.env['stock.warehouse'].browse(int(match.group(1)))

        date_today = format_tanggal_indonesia(report_date)
        data_report = self._get_data_xlsx_report(report_date, warehouse.id if warehouse else None)
        grade_order = self._get_grade_order()

        def grade_sort_key(classification):
            return _grade_sort_key(classification, grade_order)

        tz = pytz.timezone("Asia/Jakarta")
        date_local = datetime.strptime(report_date, "%Y-%m-%d")
        before_local = tz.localize(datetime.combine(date_local - timedelta(days=1), time.max))
        current_min_local = tz.localize(datetime.combine(date_local, time.min))
        current_max_local = tz.localize(datetime.combine(date_local, time.max))
        before_date = before_local.astimezone(pytz.UTC).replace(tzinfo=None)
        current_min_date = current_min_local.astimezone(pytz.UTC).replace(tzinfo=None)
        current_max_date = current_max_local.astimezone(pytz.UTC).replace(tzinfo=None)

        FONT_SIZE = 16
        _orig_add_format = workbook.add_format

        def _add_format(props=None):
            props = dict(props or {})
            props.setdefault('font_size', FONT_SIZE)
            return _orig_add_format(props)

        workbook.add_format = _add_format

        # =========================================================
        # RENDER SHEET
        # =========================================================
        def _render_sheet(sheet, warehouse_name, ovens, total_per_grade=None, grade_names=None, is_kotak=False):
            # ================= FORMATS =================
            fmt_header = workbook.add_format({'border': 1, 'bold': True, 'align': 'center', 'valign': 'vcenter'})
            fmt_label = workbook.add_format({'bold': True, 'align': 'center', 'valign': 'vcenter'})
            fmt_header_packing = workbook.add_format({'border': 1, 'bold': True, 'align': 'left', 'valign': 'vcenter'})
            fmt_number = workbook.add_format({'border': 1, 'align': 'center', 'valign': 'vcenter'})
            fmt_text_left = workbook.add_format({'border': 1, 'align': 'left', 'valign': 'vcenter'})
            fmt_text_center = workbook.add_format({'border': 1, 'align': 'center', 'valign': 'vcenter'})
            fmt_num = workbook.add_format({'border': 1, 'valign':'vcenter', 'align':'right','num_format':'#,##0'})
            fmt_num_bold = workbook.add_format({'border': 1, 'bold': True, 'valign':'vcenter', 'align':'right','num_format':'#,##0'})
            fmt_float = workbook.add_format({'border': 1, 'valign':'vcenter', 'align':'right','num_format':'#,##0.0'})
            fmt_float_bold = workbook.add_format({'border': 1, 'bold': True, 'valign':'vcenter', 'align':'right','num_format':'#,##0.0'})
            fmt_other_num = workbook.add_format({'border': 1, 'valign':'vcenter', 'align':'right','num_format':'#,##0.00'})
            fmt_other_num_bold = workbook.add_format({'border': 1, 'bold': True, 'valign':'vcenter', 'align':'right','num_format':'#,##0.00'})
            fmt_cont_bold = workbook.add_format({'border': 1, 'bold': True, 'valign':'vcenter', 'align':'right','num_format':'#,##0.00'})
            fmt_cont_total = workbook.add_format({'border': 1, 'bold': True, 'valign':'vcenter', 'align':'right','num_format':'#,##0.00', 'bg_color': '#FABF8F'})
            fmt_total = workbook.add_format({'border': 1, 'bold': True, 'align': 'right', 'valign': 'vcenter', 'num_format': '#,##0.0', 'bg_color': '#FABF8F'})
            fmt_total_center = workbook.add_format({'border': 1, 'bold': True, 'align': 'center', 'valign': 'vcenter'})
            fmt_grade_total = workbook.add_format({'border': 1, 'align': 'right', 'valign': 'vcenter'})
            fmt_grade = workbook.add_format({'border': 1, 'align': 'left', 'valign': 'vcenter', 'bold': True})

            # FORMAT TABLE AVERAGE
            avg_header = workbook.add_format({'bold': True, 'align': 'center', 'valign': 'vcenter'})
            avg_content = workbook.add_format({'align': 'center', 'valign': 'vcenter'})
            avg_number = workbook.add_format({'align': 'center', 'valign': 'vcenter'})
            avg_total = workbook.add_format({'bold': True, 'align': 'center', 'valign': 'vcenter', 'bg_color': '#FABF8F'})

            autofit = _enable_autofit(sheet, font_size=FONT_SIZE, skip_prefixes=KETERANGAN_PREFIXES)
            sheet.set_default_row(15.75)
            
            # ================= OVEN LIST =================
            oven_list = []

            for o in ovens:
                oven_key = _get_oven_key(o.get("oven"), o.get("production_date"))

                if oven_key not in oven_list:
                    oven_list.append(oven_key)

            # ================= TITLE =================
            total_oven = len(oven_list)
            total_cols = 1 + (total_oven * 2)
            last_col = total_cols - 1
            warehouse_end_col = int((total_cols - 1) * 0.7)
            date_start_col = min(warehouse_end_col + 1, last_col)

            grade_col_start = last_col + 1

            sheet.merge_range(0, 0, 0, warehouse_end_col, f"CABANG {warehouse_name}", fmt_label)
            if date_start_col == last_col:
                sheet.write(0, last_col, f"TANGGAL : {date_today}", fmt_label)
            else:
                sheet.merge_range(0, date_start_col, 0, last_col, f"TANGGAL : {date_today}", fmt_label)

            # ================= URUTAN OVEN =================
            oven_no_row = 1
            sheet.write(oven_no_row, 0, "", fmt_header)
            for index in range(total_oven):
                col = 1 + (index * 2)
                sheet.merge_range(oven_no_row, col, oven_no_row, col + 1, index + 1, fmt_header)

            # ================= HEADER ROW PACKING =================
            header_row = 2
            col = 0
            sheet.write(header_row, col, "PACKING", fmt_header_packing)
            col += 1
            for oven in oven_list:
                sheet.merge_range(header_row, col, header_row, col + 1, oven, fmt_header)
                col += 2
            
            # ================= RATA-RATA / KOTAK =================
            MAX_RATA_ROWS = 6
            rata_last_row = 0
            if grade_names:
                rata_col_label = grade_col_start
                rata_col_value = grade_col_start + 1
 
                rata_top = 0
 
                def _box_sort(label):
                    m = re.search(r'\d+(?:[.,]\d+)?', label or "")
                    return (float(m.group().replace(',', '.')) if m else 9999.0, label or "")
 
                def _rata_label(grade_name, box_label):
                    m = re.search(r'\d+(?:[.,]\d+)?', box_label or "")
                    if not m:
                        return f"{grade_name} ({box_label})" if box_label else grade_name
                    size = float(m.group().replace(',', '.'))
                    size_str = str(int(size)) if size == int(size) else m.group()
                    return f"{grade_name}{size_str}"
 
                rata_map = {}
                for o in ovens:
                    classification = o.get("classification") or ""
                    if not classification:
                        continue
 
                    grade_key = classification.split(' (')[0].strip()
                    if grade_key not in grade_names:
                        continue
 
                    m = re.search(r'\((.*)\)\s*$', classification)
                    box_label = m.group(1).strip() if m else ""
 
                    entry = rata_map.setdefault(
                        (grade_key, box_label),
                        {"avg": 0.0, "kotak": 0.0, "ovens": set()}
                    )
                    entry["ovens"].add(_get_oven_key(o.get("oven"), o.get("production_date")))
 
                    for p in o.get("products", []):
                        product_name = (p.get("product") or "").strip()
                        qty = p.get("qty", 0) or 0
 
                        if product_name.lower().startswith("kotak"):
                            entry["kotak"] += qty
                        else:
                            entry["avg"] += qty
 
                rata_rows = []
                for grade_name in grade_names:
                    boxes = sorted(
                        [b for (g, b) in rata_map.keys() if g == grade_name],
                        key=_box_sort
                    )
                    if boxes:
                        for b in boxes:
                            rata_rows.append((_rata_label(grade_name, b), rata_map[(grade_name, b)]))
                    else:
                        rata_rows.append((grade_name, None))
 
                if len(rata_rows) > MAX_RATA_ROWS:
                    detail = "\n".join(f"{i}. {label}" for i, (label, _e) in enumerate(rata_rows, 1))
                    raise ValidationError(
                        f"Tabel RATA-RATA (sheet '{warehouse_name}') melebihi batas "
                        f"{MAX_RATA_ROWS} baris.\n\n"
                        f"Grade yang dipilih pada wizard dipecah per ukuran box "
                        f"menjadi {len(rata_rows)} baris:\n{detail}\n\n"
                        f"Silakan kurangi jumlah grade yang dipilih pada wizard "
                        f"hingga maksimal {MAX_RATA_ROWS} baris, lalu cetak ulang laporan."
                    )
 
                if entry_total_oven is not None and entry_total_oven > 0:
                    base_oven_count = entry_total_oven
                else:
                    base_oven_count = total_oven or 1
 
                sheet.merge_range(rata_top, rata_col_label, rata_top, rata_col_value, "RATA - RATA", avg_header)
 
                rata_row = rata_top + 1
                avg_values = []
 
                for label, entry in rata_rows:
                    sheet.write(rata_row, rata_col_label, label, avg_content)
 
                    if entry:
                        oven_count = (len(entry["ovens"]) or 1) if average_by_grade else base_oven_count
 
                        if entry["avg"]:
                            avg_val = round(entry["avg"] / oven_count, 2)
                            sheet.write(rata_row, rata_col_value, avg_val, avg_number)
                            avg_values.append(avg_val)
                        else:
                            sheet.write(rata_row, rata_col_value, "-", avg_number)
 
                        if is_kotak and entry["kotak"]:
                            kotak_val = round(entry["kotak"] / oven_count, 2)
                            rata_row += 1
                            sheet.write(rata_row, rata_col_label, f"{label} (KOTAK)", avg_content)
                            sheet.write(rata_row, rata_col_value, kotak_val, avg_number)
                            avg_values.append(kotak_val)
                    else:
                        sheet.write(rata_row, rata_col_value, "-", avg_number)

                    rata_row += 1

                total_avg = round(sum(avg_values), 2) if avg_values else 0.0

                sheet.write(rata_row, rata_col_label, "TOTAL RATA-RATA", avg_total)
                sheet.write(rata_row, rata_col_value, total_avg if total_avg else "-", avg_total)
                rata_last_row = rata_row

            # ================= MAP DATA =================
            data_map = {}
            total_per_oven = {}

            # ================= AGGREGATE LOKAL & FUEL =================
            aggregated_special = {}  # key: product name, value: {"qty": x, "uom": y}

            other_ovens = []

            for o in ovens:
                category = o.get("product_category")
                if category in ["LOKAL", "FUEL"]:
                    for p in o.get("products", []):
                        product_name = p.get("product")
                        qty = p.get("qty", 0)
                        uom = o.get("uom_category")
                        category = o.get("product_category")
                        if product_name in aggregated_special:
                            aggregated_special[product_name]["qty"] += qty
                        else:
                            aggregated_special[product_name] = {"qty": qty, "uom": uom, "category": category}
                else:
                    other_ovens.append(o)  # keep other products for normal mapping

            # ================= MAP OTHER OVENS =================
            for o in other_ovens:
                grade = o.get("classification") or "UNCLASSIFIED"

                oven = o.get("oven")
                prod_date = o.get("production_date")

                prod_date_obj = None
                if prod_date:
                    if isinstance(prod_date, str):
                        prod_date_obj = datetime.strptime(prod_date, "%Y-%m-%d").date()
                    elif isinstance(prod_date, (datetime, date)):
                        prod_date_obj = prod_date

                if oven and prod_date_obj:
                    oven_key = f"{oven} ({prod_date_obj.strftime('%d/%m')})"
                elif oven:
                    oven_key = oven
                else:
                    oven_key = "NONE"

                data_map.setdefault(grade, {})
                data_map[grade].setdefault(oven_key, {"products": {}})
                total_per_oven.setdefault(oven_key, 0)

                for p in o.get("products", []):
                    product = p.get("product_code") or p.get("product")
                    qty = p.get("qty", 0)
                    weight = p.get("weight_per_product_attribute", 0)                    

                    data_map[grade][oven_key]["products"].setdefault(product, {"qty": 0, "weight": 0})
                    data_map[grade][oven_key]["products"][product]["qty"] += qty
                    data_map[grade][oven_key]["products"][product]["weight"] = p.get("weight_per_product_attribute", 0)

                    weight = p.get("weight_per_product_attribute", 0)
                    if o.get("product_category") == "EXPORT":
                        total_per_oven[oven_key] += qty * weight
                    else:
                        total_per_oven[oven_key] += qty

            # ================= COMPUTE TOTAL PER GRADE =================
            if total_per_grade is None:
                total_per_grade = {}
                for grade in sorted(data_map.keys(), key=grade_sort_key):
                    oven_data = data_map[grade]

            unclassified_total = sum(
                p.get("qty", 0)
                for o in ovens
                if not o.get("classification")
                for p in o.get("products", [])
            )
            if unclassified_total > 0:
                total_per_grade["UNCLASSIFIED"] = unclassified_total

            # ================= STATIC PICKING ROWS =================
            static_map = [
                ("CAMP.", "camp_tgl_briket"),
                ("UKURAN LUBANG KE STOM", "lubang_setom"),                
                ("BRKT TUNGGU JAM", "briket_tgu"),
                ("SHIFT BRIKET/PA", "shift_briket"),
                ("BKR(HR/JM)/KROAK", "bkr"),
                ("PEMBAKAR/PENUTUP", "pembakar_penutup"),
                ("ASUMSI/BERAT PER IKAT", "asumsi_berat_ikat")
            ]

            row = header_row + 1

            for label, field in static_map:
                sheet.write(row, 0, label, fmt_grade)
                col = 1

                for oven in oven_list:
                    value = ""

                    for o in ovens:
                        oven_key = _get_oven_key(o.get("oven"), o.get("production_date")) or "NONE"

                        if oven_key == oven:
                            value = o.get(field) or ""
                            break

                    sheet.merge_range(row, col, row, col + 1, value, fmt_number)
                    col += 2

                row += 1

            # ================= WRITE DATA (GRADE) =================
            grade_start_row = row
            # Turunkan tabel PRODUK bila tabel RATA-RATA (dengan baris KOTAK) terlalu panjang
            rata_shift = max(0, rata_last_row - (grade_start_row - 2))

            for grade in sorted(data_map.keys(), key=grade_sort_key):
                oven_data = data_map[grade]

                if grade == "UNCLASSIFIED":
                    all_products = set()
                    for o in ovens:
                        if not o.get("classification"):
                            for p in o.get("products", []):
                                all_products.add(o.get("product_category"))
                    if all(x in ["LOKAL", "FUEL"] for x in all_products):
                        continue  # skip baris UNCLASSIFIED

                col = 0
                sheet.write(row, col, grade, fmt_grade)
                col += 1

                for oven in oven_list:
                    data = oven_data.get(oven)
                    if data:
                        products = sorted(data["products"].items())

                        qty_str = " | ".join(
                            f"{fmt_qty(float(q['qty']))}"
                            for _, q in products
                        )

                        prod_str = " | ".join(name for name, _ in products)

                        sheet.write(row, col, qty_str, fmt_number)
                        sheet.write(row, col + 1, prod_str, fmt_text_center)

                    else:
                        sheet.write(row, col, "-", fmt_number)
                        sheet.write(row, col + 1, "-", fmt_text_center)

                    col += 2

                row += 1

            # ================= WRITE LOKAL/FUEL PER OVEN (TANPA HEADER) =================
            if aggregated_special:
                # product -> oven -> list[{qty, uom}]
                product_per_oven = {}

                for o in ovens:
                    if o.get("product_category") in ["LOKAL", "FUEL"]:
                        oven_key = _get_oven_key(o.get("oven"), o.get("production_date")) or "NONE"

                        for p in o.get("products", []):
                            product_name = p.get("product")
                            qty = p.get("qty", 0)
                            uom = o.get("uom_category")

                            product_per_oven.setdefault(product_name, {})
                            product_per_oven[product_name].setdefault(oven_key, [])
                            product_per_oven[product_name][oven_key].append({
                                "qty": qty,
                                "uom": uom,
                            })

                special_keys = sorted(
                    {
                        (product_name, item["uom"])
                        for product_name, per_oven in product_per_oven.items()
                        for items in per_oven.values()
                        for item in items
                    },
                    key=lambda k: _uom_sort_key(k[1], k[0])
                )

                for product_name, uom_str in special_keys:
                    sheet.write(row, 0, f"{product_name} ({uom_str})", fmt_grade)
                    col = 1

                    for oven in oven_list:
                        qtys = [
                            item["qty"]
                            for item in product_per_oven[product_name].get(oven, [])
                            if item["uom"] == uom_str
                        ]

                        if qtys:
                            sheet.write(row, col, " | ".join(fmt_qty(q) for q in qtys), fmt_number)
                            sheet.write(row, col + 1, uom_str, fmt_text_center)
                        else:
                            sheet.write(row, col, "-", fmt_number)
                            sheet.write(row, col + 1, "-", fmt_text_center)

                        col += 2

                    row += 1

            # ================= TOTAL ROW =================
            sheet.write(row, 0, "TOTAL QTY (KG)", fmt_header)
            col = 1

            if not oven_list:
                grade_col_start = last_col + 1
                grade_row = grade_start_row + rata_shift

            for oven in oven_list:
                total = 0.0

                for o in ovens:
                    oven_key = _get_oven_key(o.get("oven"), o.get("production_date")) or "NONE"
                    if oven_key == oven:
                        total += o.get("total_per_oven", 0)

                sheet.merge_range(row, col, row, col + 1, total if total else "-", fmt_total)
                col += 2

                # ================= TOTAL PER GRADE DI KANAN =================
                grade_col_start = last_col + 1
                grade_row_header = grade_start_row - 1 + rata_shift
                sheet.write(grade_row_header, grade_col_start, "PRODUK", fmt_header)
                sheet.write(grade_row_header, grade_col_start + 1, "QTY", fmt_header)
                sheet.write(grade_row_header, grade_col_start + 2, "TOTAL (KG)", fmt_header)
                sheet.write(grade_row_header, grade_col_start + 3, "GRADE", fmt_header)

                grade_row = grade_start_row + rata_shift
                for grade in sorted(data_map.keys(), key=grade_sort_key):
                    product_qty = {}
                    product_qty_raw = {}  # <-- tambahan

                    # ================= EXPORT =================
                    if grade not in ["LOKAL", "FUEL"]:
                        for o in ovens:
                            if (o.get("classification") or "UNCLASSIFIED") != grade:
                                continue

                            for p in o.get("products", []):
                                product = p.get("product_code") or p.get("product")
                                qty = p.get("qty", 0)
                                uom = o.get("uom_category")
                                weight = p.get("weight_per_product_attribute", 0)
                                is_cl = p.get("is_cl", False)

                                # ================= QTY ASLI =================
                                product_qty_raw[product] = product_qty_raw.get(product, 0) + qty

                                # ================= TOTAL =================
                                value = qty if is_cl else qty * weight
                                product_qty[product] = product_qty.get(product, 0) + value

                    if not product_qty:
                        continue

                    products = sorted(product_qty.keys())

                    # QTY tanpa perkalian
                    qtys = [fmt_qty(product_qty_raw[p]) for p in products]

                    # TOTAL pakai weight
                    total_grade = fmt_qty(sum(product_qty.values()))

                    sheet.write(grade_row, grade_col_start, " | ".join(products), fmt_text_center)
                    sheet.write(grade_row, grade_col_start + 1, " | ".join(qtys), fmt_text_center)
                    sheet.write(grade_row, grade_col_start + 2, total_grade, fmt_grade_total)
                    sheet.write(grade_row, grade_col_start + 3, grade, fmt_grade)

                    grade_row += 1
                    
            # ================= LOOP PRODUK LOKAL / FUEL =================
            if aggregated_special:
                special_rows = []

                for p_name, p_data in aggregated_special.items():
                    category = p_data.get("category", "-")

                    # ============================================
                    # uom -> data
                    # ============================================
                    uom_data = {}

                    for o in ovens:
                        if o.get("product_category") != category:
                            continue

                        for p in o.get("products", []):
                            if p.get("product") != p_name:
                                continue

                            qty = p.get("qty", 0)
                            uom = o.get("uom_category")
                            is_cl = p.get("is_cl", False)
                            weight = o.get("weight_per_uom_category", 1)
                            value = qty if is_cl else qty * weight

                            if uom not in uom_data:
                                uom_data[uom] = {
                                    "qty": 0,
                                    "total": 0,
                                }

                            uom_data[uom]["qty"] += qty
                            uom_data[uom]["total"] += value

                    for uom, vals in uom_data.items():
                        special_rows.append((p_name, uom, vals))

                # ============================================
                # WRITE ROW PER UOM (urut nama UoM)
                # ============================================
                for p_name, uom, vals in sorted(special_rows, key=lambda r: _uom_sort_key(r[1], r[0])):
                    sheet.write(grade_row, grade_col_start, p_name, fmt_text_center)
                    sheet.write(grade_row, grade_col_start + 1, fmt_qty(vals["qty"]), fmt_number)
                    sheet.write(grade_row, grade_col_start + 2, fmt_qty(vals["total"]), fmt_grade_total)
                    sheet.write(grade_row, grade_col_start + 3, uom, fmt_grade)

                    grade_row += 1

            # ================= TOTAL SELURUH GRADE & RATA-RATA =================
            total_all_grades = 0

            for o in ovens:
                category = o.get("product_category")

                for p in o.get("products", []):
                    qty = p.get("qty", 0)
                    weight = p.get("weight_per_product_attribute", 0)
                    weight_lokal = o.get("weight_per_uom_category", 1)
                    is_cl = p.get("is_cl", False)

                    if category == "EXPORT":
                        total_all_grades += qty * weight
                    elif category in ["LOKAL", "FUEL"]:
                        total_all_grades += qty if is_cl else qty * weight_lokal

            sheet.write(grade_row, grade_col_start + 2, total_all_grades if total_all_grades else "-", fmt_total)
            sheet.write(grade_row, grade_col_start + 3, "TTL TONASE", fmt_header)

            # rata-rata per oven
            average_per_oven = round(total_all_grades / len(oven_list), 2) if oven_list else 0.00

            sheet.write(grade_row + 1, grade_col_start + 2, average_per_oven if average_per_oven else "-", fmt_total)
            sheet.write(grade_row + 1, grade_col_start + 3, "RATA-RATA", fmt_header)


            # # ================= COLUMN WIDTH =================
            # sheet.set_column(0, 0, 25)  # PICKING / GRADE

            # col_idx = 1
            # for _ in range(total_oven):
            #     sheet.set_column(col_idx, col_idx, 7)      # QTY oven
            #     sheet.set_column(col_idx + 1, col_idx + 1, 18)  # PRODUK oven
            #     col_idx += 2

            # # ===== KOLOM KANAN (SUMMARY GRADE) =====
            # sheet.set_column(grade_col_start, grade_col_start, 40)       # PRODUK (A | B | D)
            # sheet.set_column(grade_col_start + 1, grade_col_start + 1, 25)  # QTY (2 | 4 | 6)
            # sheet.set_column(grade_col_start + 2, grade_col_start + 2, 10)  # TOTAL
            # sheet.set_column(grade_col_start + 3, grade_col_start + 3, 15)  # GRADE

            # ================= JENIS ROW =================
            jenis_row = grade_row + 1 - rata_shift

            sheet.write(jenis_row, 0, "JENIS", fmt_header)

            col = 1

            for oven in oven_list:
                value = ""

                for o in ovens:
                    oven_key = _get_oven_key(o.get("oven"), o.get("production_date")) or "NONE"

                    if oven_key == oven:
                        value = o.get("bongkaran") or ""
                        break

                sheet.merge_range(jenis_row, col, jenis_row, col + 1, value, fmt_number)
                col += 2            

            # # ================= FOOTER =================
            # footer_row = grade_row + 3
            
            # if repack_data:
            #     bongkar, menjadi = repack_data[0]

            #     if bongkar != "BONGKAR : -":
            #         sheet.merge_range(footer_row, 0, footer_row, last_col, bongkar)
            #         footer_row += 1

            #     if menjadi != "MENJADI : -":
            #         sheet.merge_range(footer_row, 0, footer_row, last_col, menjadi)
            #         footer_row += 1
            
            bp_row = grade_row + 3
            
            def _is_categ_lainnya(categ):
                while categ:
                    c_name = (categ.name or "").strip().lower()
                    if "lainnya" in c_name or "rafia" in c_name:
                        return True
                    
                    categ = categ.parent_id
                return False

            # ================= BAHAN PENOLONG =================
            sheet.merge_range(bp_row, 0, bp_row, 10, "BAHAN PENOLONG", fmt_label)
            bp_row += 1
            sheet.write(bp_row, 0, "BARANG", fmt_header)
            sheet.merge_range(bp_row, 1, bp_row, 2, "AWAL", fmt_header)
            sheet.merge_range(bp_row, 3, bp_row, 4, "TERIMA", fmt_header)
            sheet.merge_range(bp_row, 5, bp_row, 6, "KELUAR", fmt_header)
            sheet.merge_range(bp_row, 7, bp_row, 8, "SISA", fmt_header)
            sheet.merge_range(bp_row, 9, bp_row, 10, "TOTAL", fmt_header)
            bp_row += 1
            
            parent_categs = self.env['product.category'].search([
                ('name', 'in', ['BAHAN PENOLONG', 'BAHAN PACKING'])
            ])
            path_conditions = []
            path_params = []
            for categ in parent_categs:
                path_conditions.append("pc.parent_path LIKE %s")
                path_params.append(categ.parent_path + '%')

            where_path = " OR ".join(path_conditions) if path_conditions else "FALSE"

            self._cr.execute(
                f"""
                    SELECT pp.id
                    FROM product_product pp
                        JOIN product_template pt ON pt.id = pp.product_tmpl_id
                        JOIN product_category pc ON pt.categ_id = pc.id
                        JOIN uom_uom uom ON uom.id = pt.uom_id
                    WHERE pt.type = 'consu' AND ({where_path}) AND pp.active = true
                    ORDER BY pc.name asc, pt.name asc
                """,
                tuple(path_params)
            )
            variant_ids = self.env['product.product'].browse([r[0] for r in self._cr.fetchall()])
            for categ, variants_group in groupby(variant_ids, key=lambda v: v.categ_id):
                fm_pack_qty = fmt_num
                fm_pack_total = fmt_num_bold
                is_categ_lainnya = _is_categ_lainnya(categ)
                if is_categ_lainnya:
                    fm_pack_qty = fmt_other_num
                    fm_pack_total = fmt_other_num_bold

                sum_row = bp_row
                total_row = 0
                sum_ending = 0.0
                for variant in variants_group:
                    beginning_qty = variant.with_context(warehouse_id=warehouse_id, to_date=before_date).virtual_available

                    self._cr.execute(
                        """
                            SELECT sm.id FROM stock_move sm
                                JOIN stock_location src ON src.id = sm.location_id
                                JOIN stock_location dst ON dst.id = sm.location_dest_id
                            WHERE (src.warehouse_id=%s OR dst.warehouse_id=%s) AND
                                sm.product_id = %s AND sm.date BETWEEN %s AND %s AND sm.state NOT IN ('draft', 'cancel')
                            ORDER BY sm.date asc, sm.id
                        """, (warehouse_id, warehouse_id, variant.id, current_min_date, current_max_date, ))
                    move_ids = self.env['stock.move'].browse([r[0] for r in self._cr.fetchall()])
                    qty_in = sum(move.quantity if move.quantity else move.product_uom_qty for move in move_ids.filtered(lambda m: m.location_dest_id.warehouse_id.id == warehouse_id)) or 0.0
                    qty_out = sum(move.quantity if move.quantity else move.product_uom_qty for move in move_ids.filtered(lambda m: m.location_id.warehouse_id.id == warehouse_id)) or 0.0
                    ending_qty = beginning_qty + qty_in - qty_out

                    if beginning_qty != 0 or ending_qty != 0:
                        sheet.write(bp_row, 0, variant.name, fmt_text_left)
                        sheet.merge_range(bp_row, 1, bp_row, 2, beginning_qty if beginning_qty else "-", fm_pack_qty)
                        sheet.merge_range(bp_row, 3, bp_row, 4, qty_in if qty_in else "-", fm_pack_qty)
                        sheet.merge_range(bp_row, 5, bp_row, 6, qty_out if qty_out else "-", fm_pack_qty)
                        sheet.merge_range(bp_row, 7, bp_row, 8, ending_qty if ending_qty else "-", fm_pack_qty)

                        bp_row += 1
                        total_row += 1
                        sum_ending += ending_qty

                if total_row != 0:
                    sheet.merge_range(sum_row, 9, sum_row + (total_row - 1 if total_row > 0 else 0), 10, sum_ending if sum_ending != 0 else "-", fm_pack_total)

            # ================= PRODUCT EXPORT =================
            elf_row = grade_row + 3
            elf_col = 12

            self._cr.execute(
                """
                    SELECT pp.id
                    FROM product_product pp
                        JOIN product_template pt ON pt.id = pp.product_tmpl_id
                        JOIN product_category pc ON pt.categ_id = pc.id
                    WHERE pt.type = 'consu' AND pc.name IN ('EXPORT') AND pp.active = true
                    ORDER BY pt.name->>'id_ID' asc
                """)
            export_ids = self.env['product.product'].browse([r[0] for r in self._cr.fetchall()])

            self._cr.execute(
                """
                    SELECT pp.id
                    FROM product_product pp
                        JOIN product_template pt ON pt.id = pp.product_tmpl_id
                        JOIN product_category pc ON pt.categ_id = pc.id
                    WHERE pt.type = 'consu' AND pc.name IN (%s) AND UPPER(pt.name->>'id_ID') NOT IN ('SCRAP', 'FUEL JUMBO BAG') AND pp.active = true
                    ORDER BY pt.name->>'id_ID' asc
                """, ('FUEL',))
            export_ids |= self.env['product.product'].browse([r[0] for r in self._cr.fetchall()])

            def get_attr_ptav(variant, attr_name):
                for ptav in variant.product_template_attribute_value_ids:
                    if ptav.attribute_id.name.lower() == attr_name.lower():
                        return ptav

                return self.env['product.template.attribute.value']

            export_data = defaultdict(lambda: defaultdict(lambda: defaultdict(float)))
            cont_data = defaultdict(lambda: defaultdict(lambda: defaultdict(float)))
            box_weight_map = {}

            for variant in export_ids:
                box_ptav = get_attr_ptav(variant, 'BOX')
                grade_ptav = get_attr_ptav(variant, 'Grade')
                cont_ptav = get_attr_ptav(variant, 'CONT')

                box = box_ptav.name or 'TANPA BOX'
                grade = grade_ptav.name or 'FUEL'
                desain = variant.name

                try:
                    cont_rate = float(cont_ptav.name) if cont_ptav.name else 0.0
                except ValueError:
                    cont_rate = 0.0

                if box not in box_weight_map:
                    box_weight_map[box] = box_ptav.product_attribute_value_id.weight_per_product_attribute or 0.0

                if grade == 'FUEL' or variant.categ_id.name == 'FUEL':
                    self._cr.execute(
                        """
                            SELECT SUM(
                                CASE WHEN dl.warehouse_id = %s
                                    THEN COALESCE(NULLIF(sm.quantity, 0), sm.product_uom_qty, 0)
                                    ELSE -COALESCE(NULLIF(sm.quantity, 0), sm.product_uom_qty, 0)
                                END
                            ) FROM stock_move sm
                                JOIN stock_location sl ON sl.id = sm.location_id
                                JOIN stock_location dl ON dl.id = sm.location_dest_id
                            WHERE (sl.warehouse_id=%s OR dl.warehouse_id=%s) AND sm.product_id = %s AND sm.date<=%s AND sm.state NOT IN ('draft', 'cancel')
                        """, (warehouse_id, warehouse_id, warehouse_id, variant.id, current_max_date, ))
                    qty = self._cr.fetchone()[0] or 0.0
                else:
                    qty = variant.with_context(warehouse_id=warehouse_id, to_date=current_max_date).virtual_available

                export_data[box][desain][grade] += qty
                if cont_rate:
                    cont_data[box][desain][grade] += (qty / cont_rate)

            # ---------------------------------------------------------
            # 1. GET BOX HEIGHT & WIDTH
            # ---------------------------------------------------------
            box_infos = []
            for box in sorted(export_data.keys(), key=lambda b: box_weight_map.get(b, 0.0)):
                desain_dict = export_data[box]

                grade_totals = defaultdict(float)
                for desain, grade_qty in desain_dict.items():
                    for grade, qty in grade_qty.items():
                        grade_totals[grade] += qty

                grades = sorted(
                    (g for g, total in grade_totals.items() if total != 0),
                    key=lambda g: (g == 'FUEL', g)
                )
                if not grades:
                    continue

                valid_rows = [
                    (desain, grade_qty)
                    for desain, grade_qty in desain_dict.items()
                    if sum(grade_qty.get(g, 0.0) for g in grades) != 0
                ]
                if not valid_rows:
                    continue

                box_infos.append({
                    'box': box,
                    'grades': grades,
                    'rows': valid_rows,
                    'width': len(grades) + 3,
                })

            # ---------------------------------------------------------
            # 2. WRITE BOX
            # ---------------------------------------------------------
            def _write_box(info, start_row):
                box = info['box']
                grades = info['grades']
                n = len(grades)
                r = start_row

                sheet.merge_range(r, elf_col, r, elf_col + n + 2, box, fmt_header)
                r += 1

                sheet.write(r, elf_col, "DESAIN", fmt_header)
                for i, grade in enumerate(grades):
                    sheet.write(r, elf_col + i + 1, grade, fmt_header)
                sheet.write(r, elf_col + n + 1, "TOTAL", fmt_header)
                sheet.write(r, elf_col + n + 2, "CONT", fmt_header)
                r += 1

                total_per_grade = defaultdict(float)
                cont_per_grade = defaultdict(float)
                grand_total_export = 0.0
                cont_total_export = 0.0

                for desain, grade_qty in info['rows']:
                    row_total = sum(grade_qty.get(g, 0.0) for g in grades)
                    sheet.write(r, elf_col, desain, fmt_text_left)

                    row_cont_result = 0.0
                    for i, grade in enumerate(grades):
                        qty = grade_qty.get(grade, 0.0)
                        sheet.write(r, elf_col + i + 1, qty if qty != 0 else "-", fmt_num)
                        total_per_grade[grade] += qty

                        cont_contrib = cont_data.get(box, {}).get(desain, {}).get(grade, 0.0)
                        cont_per_grade[grade] += cont_contrib
                        row_cont_result += cont_contrib

                    sheet.write(r, elf_col + n + 1, row_total, fmt_num)
                    sheet.write(r, elf_col + n + 2, row_cont_result if row_cont_result != 0 else "-", fmt_cont_bold)

                    grand_total_export += row_total
                    cont_total_export += row_cont_result
                    r += 1

                sheet.write(r, elf_col, "TOTAL", fmt_header)
                sheet.write(r + 1, elf_col, "CONT", fmt_header)
                for i, grade in enumerate(grades):
                    sheet.write(r, elf_col + i + 1, total_per_grade[grade] if total_per_grade[grade] != 0 else "-", fmt_num_bold)
                    sheet.write(r + 1, elf_col + i + 1, cont_per_grade[grade] if cont_per_grade[grade] != 0 else "-", fmt_cont_bold)

                sheet.write(r, elf_col + n + 1, grand_total_export if grand_total_export != 0 else "-", fmt_num_bold)
                sheet.write(r + 1, elf_col + n + 1, cont_total_export if cont_total_export != 0 else "-", fmt_cont_bold)
                sheet.merge_range(r, elf_col + n + 2, r + 1, elf_col + n + 2,
                                  cont_total_export if cont_total_export != 0 else "-", fmt_cont_bold)

                return r + 3, cont_total_export

            SIDE_WIDTH = 4
            cont_gt_export = 0.0
            side_row = elf_row
            side_col = elf_col

            if box_infos:
                widest = max(box_infos, key=lambda i: i['width'])
                widest_idx = box_infos.index(widest)

                for idx, info in enumerate(box_infos):
                    elf_row, cont = _write_box(info, elf_row)
                    cont_gt_export += cont

                    if idx == widest_idx:
                        side_row = elf_row

                after = box_infos[widest_idx + 1:]
                left_needed = (elf_col + max(i['width'] for i in after) + 1) if after else elf_col

                side_col = left_needed

            # ---------------------------------------------------------
            # 4. KARTU STOK LOKAL / SCRAP / AVALAN
            # ---------------------------------------------------------
            def get_qty_per_uom(product, warehouse_id, current_max_date):
                moves = product.stock_move_ids.filtered(
                    lambda m: m.state not in ('draft', 'cancel')
                    and m.date and m.date <= current_max_date
                    and (
                        (m.location_id.warehouse_id and m.location_id.warehouse_id.id == warehouse_id)
                        or (m.location_dest_id.warehouse_id and m.location_dest_id.warehouse_id.id == warehouse_id)
                    )
                )

                uom_data = defaultdict(lambda: {'qty': 0.0, 'weight': 0.0})

                for move in moves:
                    uom = move.product_uom
                    is_incoming = move.location_dest_id.warehouse_id and move.location_dest_id.warehouse_id.id == warehouse_id and move.location_dest_id.usage == 'internal'
                    is_outgoing = move.location_id.warehouse_id and move.location_id.warehouse_id.id == warehouse_id and move.location_id.usage == 'internal'

                    if is_incoming and not is_outgoing:
                        uom_data[uom]['qty'] += move.quantity or move.product_uom_qty
                    elif is_outgoing and not is_incoming:
                        uom_data[uom]['qty'] -= move.quantity or move.product_uom_qty

                    uom_data[uom]['weight'] = uom.weight_per_uom_category or 0.0

                return uom_data

            def write_category_section(sheet, start_row, start_col, label, category_name,
                                       warehouse_id, current_max_date,
                                       fmt_label, fmt_header, fmt_text_left, fmt_num, fmt_num_bold):

                self._cr.execute(
                    """
                        SELECT pp.id
                        FROM product_product pp
                            JOIN product_template pt ON pt.id = pp.product_tmpl_id
                            JOIN product_category pc ON pt.categ_id = pc.id
                        WHERE pt.type = 'consu' AND pc.name IN (%s) AND pp.active = true
                        ORDER BY pt.name->>'id_ID' asc
                    """, (category_name,))
                product_ids = self.env['product.product'].browse([r[0] for r in self._cr.fetchall()])
                if category_name == 'FUEL':
                    self._cr.execute(
                        """
                            SELECT pp.id
                            FROM product_product pp
                                JOIN product_template pt ON pt.id = pp.product_tmpl_id
                                JOIN product_category pc ON pt.categ_id = pc.id
                            WHERE pt.type = 'consu' AND pc.name IN (%s) AND UPPER(pt.name->>'id_ID') IN ('SCRAP', 'FUEL JUMBO BAG') AND pp.active = true
                            ORDER BY pt.name->>'id_ID' asc
                        """, (category_name,))
                    product_ids = self.env['product.product'].browse([r[0] for r in self._cr.fetchall()])

                rows = []
                qty_total = 0.0
                grand_total = 0.0

                for product in product_ids:
                    uom_data = get_qty_per_uom(product, warehouse_id, current_max_date)

                    for uom in sorted(uom_data.keys(), key=lambda u: u.name):
                        data = uom_data[uom]
                        qty = data['qty']
                        weight = data['weight']
                        total = qty * weight

                        if qty != 0:
                            desain_label = f"{product.name} ({uom.name})" if len(uom_data) > 1 else product.name
                            rows.append((desain_label, weight, qty, total))
                            qty_total += qty
                            grand_total += total

                if not rows:
                    return start_row

                r = start_row
                c = start_col

                sheet.merge_range(r, c, r, c + 3, label, fmt_label)
                r += 1
                sheet.write(r, c, "DESAIN", fmt_header)
                sheet.write(r, c + 1, "BERAT", fmt_header)
                sheet.write(r, c + 2, "QTY", fmt_header)
                sheet.write(r, c + 3, "TOTAL", fmt_header)
                r += 1

                for desain_label, weight, qty, total in rows:
                    sheet.write(r, c, desain_label, fmt_text_left)
                    sheet.write(r, c + 1, weight if weight != 0 else "-", fmt_float)
                    sheet.write(r, c + 2, qty if qty != 0 else "-", fmt_num)
                    sheet.write(r, c + 3, total if total != 0 else "-", fmt_num)
                    r += 1

                sheet.merge_range(r, c, r, c + 1, "TOTAL", fmt_header)
                sheet.write(r, c + 2, qty_total if qty_total != 0 else "-", fmt_num_bold)
                sheet.write(r, c + 3, grand_total if grand_total != 0 else "-", fmt_num_bold)
                r += 2

                return r

            for label, categ in (("LOKAL", "LOKAL"), ("SCRAP", "FUEL"), ("AVALAN", "AVALAN")):
                side_row = write_category_section(
                    sheet, side_row, side_col, label, categ, warehouse_id, current_max_date,
                    fmt_label, fmt_header, fmt_text_left, fmt_num, fmt_num_bold
                )

            # ---------------------------------------------------------
            # 5. TOTAL BOX EXPORT
            # ---------------------------------------------------------
            sheet.merge_range(side_row, side_col, side_row, side_col + 1, "TOTAL BOX EXPORT", fmt_header)
            sheet.write(side_row + 1, side_col, "CONT", fmt_header)
            sheet.write(side_row + 1, side_col + 1,
                        cont_gt_export if cont_gt_export != 0 else "-", fmt_cont_total)
            side_row += 3

            # ---------------------------------------------------------
            # 6. KETERANGAN (REPACK, PENGIRIMAN, INTERNAL, OPNAME, CATATAN)
            # ---------------------------------------------------------
            sheet_wh = warehouse or self.env['stock.warehouse'].search(
                [('name', '=', warehouse_name)], limit=1)
            if sheet_wh:
                # rentang sama dengan tabel di atas (scheduled_date::date)
                day = date_local.date()
                side_row = self._write_keterangan(
                    workbook, sheet, side_row, side_col,
                    self._get_keterangan(
                        sheet_wh,
                        datetime.combine(day, time.min),
                        datetime.combine(day, time.max)))

            # tinggi baris mengikuti sisi yang paling panjang
            elf_row = max(elf_row, side_row)

            _logger.warning(">>> SET ROW HEIGHT 15.01 sheet=%s rows=%s", sheet.get_name(), elf_row + 100)
            for r in range(0, elf_row + 100):
                sheet.set_row(r, 15.01)

            for r in range(0, elf_row + 5):
                sheet.set_row(r, 15.75)

            autofit()

        # =========================================================
        # CASE 1 : SINGLE WAREHOUSE
        # =========================================================
        if warehouse:
            wh_name = warehouse.name
            ovens = data_report.get(wh_name, {}).get("ovens", [])
            total_per_grade = data_report.get(wh_name, {}).get("total_per_grade")
            sheet = workbook.add_worksheet(wh_name[:31])
            _render_sheet(sheet, wh_name, ovens, total_per_grade=total_per_grade,
                                      grade_names=grade_names, is_kotak=is_kotak)

        # =========================================================
        # CASE 2 : ALL WAREHOUSE
        # =========================================================
        else:
            for wh_name, wh_data in data_report.items():
                ovens = wh_data.get("ovens", [])
                total_per_grade = wh_data.get("total_per_grade")
                sheet = workbook.add_worksheet(wh_name[:31])
                _render_sheet(sheet, wh_name, ovens, total_per_grade=total_per_grade,
                                              grade_names=grade_names, is_kotak=is_kotak)