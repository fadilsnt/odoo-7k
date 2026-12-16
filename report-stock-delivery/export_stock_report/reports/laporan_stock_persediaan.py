from odoo import models, api
from collections import defaultdict
from datetime import datetime, time, date, timedelta
import re
import random
import logging
import pytz
from odoo.tools import float_is_zero

_logger = logging.getLogger(__name__)

class ReportStockWarehouse(models.AbstractModel):
    _name = 'report.export_stock_report.stok_persediaan_report'
    _description = 'Stock Report by Warehouse'

    @api.model
    def _get_report_values(self, docids, data=None):
        wizard = self.env['wizard.laporan.persediaan'].browse(docids)
        
        tz = pytz.timezone("Asia/Jakarta")
        end_date_local = datetime.strptime(str(wizard.end_date), "%Y-%m-%d")
        end_max_local = tz.localize(datetime.combine(end_date_local, time.max))
        end_max_date = end_max_local.astimezone(pytz.UTC).replace(tzinfo=None)

        if wizard.kategori_selection in ['all', 'lokal', 'export']:
            # ===== Domain picking =====
            move_domain = [
                ('picking_id.picking_type_code', '=', 'incoming'),
                ('picking_id.scheduled_date', '<=', wizard.end_date),
                (
                    'picking_id.picking_type_id.warehouse_id',
                    'in',
                    wizard.warehouse_ids.ids or self.env['stock.warehouse'].search([]).ids
                ),
                ('state', 'not in', ['draft', 'cancel']),
            ]

            # filter salesperson
            if wizard.sales_person_ids:
                move_domain.append(('owner_id', 'in', wizard.sales_person_ids.ids))

            moves = self.env['stock.move'].search(move_domain)
            _logger.info("MOVE COUNT = %s", len(moves))

            
            pickings = moves.mapped('picking_id')

            # ===== Struktur hasil utama =====
            results = defaultdict(
                lambda: defaultdict(
                    lambda: defaultdict(
                        lambda: defaultdict(lambda: {"box": 0, "cont": 0, "grade": None, "name_product": None})
                    )
                )
            )

            warehouses = set()
            products = set()
            grades = set()
            colors = ["#d97c7c", "#7c9bd9", "#7cd99b", "#d9b37c", "#9e7cd9"]
            bg_color = random.choice(colors)

            grand_totals = {"box": 0, "cont": 0}
            warehouse_totals = defaultdict(lambda: {"box": 0, "cont": 0})
            # ===== change here: customer_totals per warehouse + total =====
            customer_totals = defaultdict(lambda: defaultdict(lambda: defaultdict(lambda: {"box": 0, "cont": 0})))

            # ===== Loop picking & move line =====
            seen_quant = set()  # untuk menghindari double counting per (product, owner, warehouse)

            def add_row(product, partner, wh):
                # kategori filter tetap sama
                categ_name = (product.categ_id.name or "").lower()
                if wizard.kategori_selection in ("export", "lokal") and categ_name != wizard.kategori_selection:
                    return

                if wizard.sales_person_ids and partner.id not in wizard.sales_person_ids.ids:
                    return

                # key untuk mencegah hitungan berulang sama (product, owner, warehouse)
                seen_key = (product.id, partner.id, wh.id)
                if seen_key in seen_quant:
                    return
                seen_quant.add(seen_key)

                qty = self._get_stock_qty(product, wh, end_max_date)
                is_transit = self._is_transit_warehouse(wh)
                # gudang transit: jangan buat baris kosong untuk produk yang stoknya sudah habis
                if is_transit and float_is_zero(qty, precision_rounding=product.uom_id.rounding):
                    return

                wh_name = wh.name
                warehouses.add(wh_name)
                salesperson = partner.name or "TANPA OWNER"
                customer = product.sales_person_ids[0].name if product.sales_person_ids else 'None'
                prod = product.display_name
                products.add(prod)

                grade = self._get_grade(product)
                if grade:
                    grades.add(grade)

                box = qty
                cont_capacity = self._get_cont_capacity(product)
                cont = qty / cont_capacity if cont_capacity else 0

                # Simpan ke results
                data_dict = results[salesperson][customer][prod][wh_name]
                data_dict["box"] += box
                data_dict["cont"] += cont
                data_dict["grade"] = grade
                data_dict["name_product"] = product.name

                # Total per warehouse
                warehouse_totals[wh_name]["box"] += box
                warehouse_totals[wh_name]["cont"] += cont

                # === customer_totals: per warehouse ===
                customer_totals[salesperson][customer][wh_name]["box"] += box
                customer_totals[salesperson][customer][wh_name]["cont"] += cont
                # and accumulate total under key "total"
                customer_totals[salesperson][customer]["total"]["box"] += box
                customer_totals[salesperson][customer]["total"]["cont"] += cont

                # Total global
                grand_totals["box"] += box
                grand_totals["cont"] += cont

            # --- Gudang selain transit: berdasarkan penerimaan (tidak berubah) ---
            for picking in pickings:
                wh = picking.picking_type_id.warehouse_id
                if self._is_transit_warehouse(wh):
                    continue
                warehouses.add(wh.name)

                for ml in picking.move_line_ids:
                    # ambil salesperson dari move
                    partner = ml.move_id.owner_id
                    if partner:
                        add_row(ml.product_id, partner, wh)

            # --- Gudang transit: barang masuk lewat Transfer Internal dll ---
            selected_warehouses = wizard.warehouse_ids or self.env['stock.warehouse'].search([])
            for wh in selected_warehouses.filtered(self._is_transit_warehouse):
                warehouses.add(wh.name)
                for product, partner in self._get_transit_products(wh, end_max_date):
                    add_row(product, partner, wh)

            # ===== Hitung total per produk (per warehouse & total) =====
            product_group_totals = defaultdict(lambda: defaultdict(lambda: defaultdict(lambda: {"box": 0, "cont": 0})))
            for sp, custs in results.items():
                for cust, prods in custs.items():
                    for prod_name, wh_data in prods.items():
                        base_name = re.sub(r'\s*\(.*?\)', '', prod_name).strip()
                        for wh_name, vals in wh_data.items():
                            product_group_totals[cust][base_name][wh_name]["box"] += vals.get("box", 0)
                            product_group_totals[cust][base_name][wh_name]["cont"] += vals.get("cont", 0)
                            product_group_totals[cust][base_name]["total"]["box"] += vals.get("box", 0)
                            product_group_totals[cust][base_name]["total"]["cont"] += vals.get("cont", 0)

            # =====================================================================
            # BARU: Grouping produk per customer berdasarkan NAMA PRODUK ASLI
            # (product.name), bukan berdasarkan string display_name.
            #
            # Ini dipakai di template supaya baris "TOTAL <nama produk>" hanya
            # dicetak SEKALI di akhir grup (menggabungkan semua grade/varian),
            # bukan setelah setiap baris grade seperti bug sebelumnya (kasus
            # FIREBRAND 10 KG dan FIREHEX 10 KG yang tiap grade dapat TOTAL
            # sendiri-sendiri).
            #
            # Struktur:
            # customer_product_groups[salesperson][customer] = [
            #     {"base_name": "FIREBRAND 10 KG", "prods": ["FIREBRAND 10 KG (A)", "FIREBRAND 10 KG (AB)", ...]},
            #     ...
            # ]
            # =====================================================================
            products_sorted = sorted(list(products))
            customer_product_groups = defaultdict(dict)
            for sp, custs in results.items():
                for cust_name, prod_data in custs.items():
                    # urutan sama seperti sebelumnya (mengikuti urutan alfabetis global)
                    prods_in_cust = [p for p in products_sorted if p in prod_data]

                    groups = {}
                    order = []
                    for prod in prods_in_cust:
                        # ambil nama produk ASLI (product.name) dari data yang tersimpan,
                        # bukan hasil split string display_name yang rawan salah.
                        name_product = None
                        for wh_name, vals in prod_data[prod].items():
                            if vals.get('name_product'):
                                name_product = vals['name_product']
                                break
                        if not name_product:
                            # fallback jika name_product tidak tersimpan
                            name_product = prod.split('(')[0].strip()

                        if name_product not in groups:
                            groups[name_product] = []
                            order.append(name_product)
                        groups[name_product].append(prod)

                    customer_product_groups[sp][cust_name] = [
                        {"base_name": base_name, "prods": groups[base_name]}
                        for base_name in order
                    ]

            uoms = self.env['uom.uom'].search([('category_id.name', '=', 'BOX')], order="factor ASC")
            warehouse_uom_totals = defaultdict(lambda: defaultdict(float))
            grand_uom_totals = defaultdict(float)

            warehouse_uom_totals_count = defaultdict(lambda: defaultdict(float))
            grand_uom_totals_count = defaultdict(float)

            for wh_name in warehouses:
                qty_box = warehouse_totals[wh_name]["box"]
                qty_cont = warehouse_totals[wh_name]["cont"]

                # === versi dari BOX ===
                warehouse_uom_totals[wh_name]['total_count'] += qty_box
                grand_uom_totals['total_count'] += qty_box

                for uom in uoms:
                    converted_qty = qty_box / uom.factor if uom.factor else 0
                    warehouse_uom_totals[wh_name][uom.id] += converted_qty
                    grand_uom_totals[uom.id] += converted_qty

                # === versi dari COUNT ===
                warehouse_uom_totals_count[wh_name]['total_count'] += qty_cont
                grand_uom_totals_count['total_count'] += qty_cont

                for uom in uoms:
                    converted_qty_count = qty_cont / uom.factor if uom.factor else 0
                    warehouse_uom_totals_count[wh_name][uom.id] += converted_qty_count
                    grand_uom_totals_count[uom.id] += converted_qty_count

            # ===== TOTAL PER UoM PER WAREHOUSE (pivot) =====
            total_per_uom_warehouse = defaultdict(
                lambda: defaultdict(
                    lambda: defaultdict(lambda: defaultdict(float))
                )
            )
            # Struktur: total_per_uom_warehouse[uom_name][product][warehouse]['converted']

            for uom in uoms:
                uom_name = uom.name
                uom_factor = uom.factor or 1

                for sp, custs in results.items():
                    for cust, prods in custs.items():
                        for prod_name, wh_data in prods.items():
                            match = re.search(r'\((.*?)\)', prod_name)
                            grade = match.group(1) if match else None

                            for wh_name, vals in wh_data.items():
                                qty_box = vals.get("box", 0)
                                converted = qty_box / uom_factor if uom_factor else 0
                                total_per_uom_warehouse[uom_name][prod_name][wh_name]['converted'] += converted
                                total_per_uom_warehouse[uom_name][prod_name][wh_name]['grade'] = grade

            # ======== Tambahan baru: TOTAL KESELURUHAN PER WAREHOUSE (BARU) ========
            stock_domain = [
                ('date', '<=', wizard.end_date),
                ('state', 'not in', ['draft', 'cancel']),
                # ('location_dest_id.warehouse_id', 'in', wizard.warehouse_ids.ids),
            ]
            move_lines = self.env['stock.move.line'].search(stock_domain)

            total_warehouse_summary_new = defaultdict(lambda: defaultdict(float))
            grand_total_summary_new = defaultdict(float)
            all_uoms_new = set()

            for line in move_lines:
                wh = line.location_dest_id.warehouse_id
                if not wh:
                    continue
                wh_name = wh.name
                uom_name = line.product_uom_id.name or 'Unknown'

                total_warehouse_summary_new[wh_name][uom_name] += line.quantity
                total_warehouse_summary_new[wh_name]['Total Count (BOX)'] += line.quantity
                total_warehouse_summary_new[wh_name]['CONT'] += line.quantity / 3100
                all_uoms_new.add(uom_name)

            # === Hitung GRAND TOTAL ===
            for wh_data in total_warehouse_summary_new.values():
                for uom_name, qty in wh_data.items():
                    grand_total_summary_new[uom_name] += qty

            total_warehouse_summary_new['GRAND TOTAL'] = grand_total_summary_new
            total_warehouse_summary_new = dict(sorted(total_warehouse_summary_new.items(), key=lambda x: x[0].lower()))

            # === UoM yang muncul di data saja ===
            uoms_used_new = [{'name': name} for name in sorted(all_uoms_new)]

            # ====== Tambahan: Hitung Total per Salesperson ======
            salesperson_totals = defaultdict(lambda: defaultdict(lambda: {"box": 0, "cont": 0}))

            for sp, custs in customer_totals.items():
                for cust_name, whs in custs.items():
                    # akumulasi per warehouse dari customer_totals
                    for wh_name, vals in whs.items():
                        if wh_name == 'total':
                            continue
                        salesperson_totals[sp][wh_name]["box"] += vals.get("box", 0)
                        salesperson_totals[sp][wh_name]["cont"] += vals.get("cont", 0)

                    # total keseluruhan per salesperson
                    salesperson_totals[sp]["total"]["box"] += whs.get("total", {}).get("box", 0)
                    salesperson_totals[sp]["total"]["cont"] += whs.get("total", {}).get("cont", 0)

            # ====== Tambahan baru: Grand Total per Warehouse ======
            grand_totals_per_wh = defaultdict(lambda: {"box": 0, "cont": 0})
            grand_totals_per_wh["total"] = {"box": 0, "cont": 0}

            for sp, custs in customer_totals.items():
                for cust_name, whs in custs.items():
                    for wh_name, vals in whs.items():
                        if wh_name == "total":
                            continue
                        grand_totals_per_wh[wh_name]["box"] += vals.get("box", 0)
                        grand_totals_per_wh[wh_name]["cont"] += vals.get("cont", 0)
                        # Total keseluruhan semua warehouse
                        grand_totals_per_wh["total"]["box"] += vals.get("box", 0)
                        grand_totals_per_wh["total"]["cont"] += vals.get("cont", 0)

            if wizard.warehouse_ids:
                ordered_warehouses = wizard.warehouse_ids.mapped('name')
            else:
                ordered_warehouses = sorted(list(warehouses))

            return {
                "doc_ids": docids,
                "doc_model": "stock.report.wizard",
                "docs": wizard,
                "results": results,
                "warehouses": ordered_warehouses,
                "products": sorted(list(products)),
                "grades": sorted(list(grades)),
                "time": time,
                "bg_color": bg_color,
                "grand_totals": grand_totals,
                "warehouse_totals": warehouse_totals,
                "customer_totals": customer_totals,
                "uoms": [{"id": u.id, "name": u.name, "factor": u.factor} for u in uoms],
                "warehouse_uom_totals": warehouse_uom_totals,
                "grand_uom_totals": grand_uom_totals,
                "grand_uom_totals_count" : grand_uom_totals_count,
                "product_group_totals": product_group_totals,
                "customer_product_groups": customer_product_groups,
                "uoms_new": uoms_used_new,
                "total_warehouse_summary_new": total_warehouse_summary_new,
                "salesperson_totals": salesperson_totals,
                "grand_totals_per_wh": grand_totals_per_wh,
            }
        else:
            #kategori fuel
            move_domain = [
                ('state', 'not in', ['draft', 'cancel']),
                ('date', '<=', wizard.end_date),
                ('location_dest_id.warehouse_id', 'in',
                wizard.warehouse_ids.ids or self.env['stock.warehouse'].search([]).ids),
            ]

            move_lines = self.env['stock.move.line'].search(move_domain)

            results = defaultdict(lambda: defaultdict(lambda: {
                "box": 0.0,
                "kg": 0.0,
                "cont": 0.0
            }))

            product_totals = defaultdict(lambda: {
                "box": 0.0,
                "kg": 0.0,
                "cont": 0.0
            })

            grand_total_cont = 0.0
            warehouse_totals = {"box": 0.0, "kg": 0.0, "cont": 0.0}

            seen = set()

            for line in move_lines:
                wh = line.location_dest_id.warehouse_id
                if not wh:
                    continue

                product = line.product_id
                if (product.categ_id.name or "").lower() != "fuel":
                    continue

                product_name = (product.name or '').upper()
                if product_name in ['SCRAP', 'FUEL JUMBO BAG']:
                    continue

                key = (wh.id, product.id)
                if key in seen:
                    continue
                seen.add(key)

                qty = line.quantity or line.product_uom_qty or 0.0
                uom = line.product_uom_id
                # =============================
                # DESIGN DARI UOM MOVE LINE
                # =============================
                design_name = f"{product.name} {uom.name}"

                # =============================
                # BOX = QTY MOVE LINE
                # =============================
                box = qty

                # =============================
                # KG = QTY x RATIO UOM MOVE LINE
                # =============================
                ratio = uom.ratio or 1
                kg = box * ratio

                # =============================
                # CONT (kalau masih pakai function lama)
                # =============================
                _, _, cont_capacity = self._get_fuel_variant_values(product)
                cont = box / cont_capacity if cont_capacity else 0.0

                # =============================
                # SIMPAN PER WAREHOUSE & DESIGN
                # =============================
                results[wh.name][design_name]["box"] += box
                results[wh.name][design_name]["kg"] += kg
                results[wh.name][design_name]["cont"] += cont

                # =============================
                # TOTAL PER DESIGN
                # =============================
                product_totals[design_name]["box"] += box
                product_totals[design_name]["kg"] += kg
                product_totals[design_name]["cont"] += cont

                # =============================
                # GRAND TOTAL
                # =============================
                warehouse_totals["box"] += box
                warehouse_totals["kg"] += kg
                warehouse_totals["cont"] += cont

                grand_total_cont += cont

             
            #product fuel jumbo bag 
            results_jumbo_bag = defaultdict(lambda: {
                "box": 0.0,
                "kg": 0.0,
                "cont": 0.0
            })

            jumbo_totals = {
                "box": 0.0,
                "kg": 0.0,
                "cont": 0.0,
            }

            seen = set()
            cont_value_jumbo = 0.0  # disimpan sekali, karena cuma 1 product

            for line in move_lines:
                wh = line.location_dest_id.warehouse_id
                if not wh:
                    continue

                product = line.product_id

                # === FILTER PRODUCT ===
                if (product.name or '').upper() != 'FUEL JUMBO BAG':
                    continue

                key = (wh.id, product.id)
                if key in seen:
                    continue
                seen.add(key)

                # === QTY BOX (ON HAND) ===
                # quant_domain = [
                #     ('product_id', '=', product.id),
                #     ('location_id', 'child_of', wh.view_location_id.id),
                # ]
                # qty = sum(self.env['stock.quant'].search(quant_domain).mapped('quantity'))
                qty = self._get_stock_qty(product, wh, end_max_date)
                if not qty:
                    continue

                # === AMBIL CONT VALUE (1x saja) ===
                _, _, cont_value = self._get_fuel_variant_values(product)
                cont_value_jumbo = cont_value or cont_value_jumbo

                # === HITUNG PER WAREHOUSE ===
                box = qty
                kg = box * 500
                cont = kg / cont_value_jumbo if cont_value_jumbo else 0

                results_jumbo_bag[wh.name]["box"] = box
                results_jumbo_bag[wh.name]["kg"] = kg
                results_jumbo_bag[wh.name]["cont"] = cont

                # === AKUMULASI TOTAL BOX ===
                jumbo_totals["box"] += box

            jumbo_totals["kg"] = jumbo_totals["box"] * 500

            jumbo_totals["cont"] = (
                jumbo_totals["kg"] / cont_value_jumbo
                if cont_value_jumbo else 0
            )

            scrap_results = defaultdict(lambda: {
                "variants": {
                    'KRG 20 KG': 0.0,
                    'KRG 550 KG': 0.0,
                    'KRG 600 KG': 0.0,
                }
            })

            scrap_totals = {
                'qty_20': 0.0,
            }

            seen = set()

            for line in move_lines:
                wh = line.location_dest_id.warehouse_id
                if not wh:
                    continue

                product = line.product_id
                product_name = (product.name or '').upper()

                # === HANYA SCRAP ===
                if 'SCRAP' not in product_name:
                    continue

                key = (wh.id, product.id)
                if key in seen:
                    continue
                seen.add(key)

                # === QTY ON HAND ===
                # quant_domain = [
                #     ('product_id', '=', product.id),
                #     ('location_id', 'child_of', wh.view_location_id.id),
                # ]
                # qty = sum(self.env['stock.quant'].search(quant_domain).mapped('quantity'))
                qty = self._get_stock_qty(product, wh, end_max_date)
                if not qty:
                    continue

                # === ISI KE KRG 20 KG ===
                scrap_results[wh.name]["variants"]['KRG 20 KG'] += qty

                # === TOTAL GLOBAL ===
                scrap_totals['qty_20'] += qty



            return {
                "docs": wizard,
                "results": results,
                "results_jumbo_bag": results_jumbo_bag,
                "jumbo_totals": jumbo_totals,
                "warehouse_totals": warehouse_totals,
                "scrap_results": scrap_results,
                "scrap_totals": scrap_totals,
                "product_totals": product_totals,
                "grand_total_cont": grand_total_cont,
            }
        


    # ------------------------------------------------------------------
    # Qty persediaan per gudang
    # ------------------------------------------------------------------
    def _is_transit_warehouse(self, warehouse):
        return 'transit' in (warehouse.name or '').lower()

    # ------------------------------------------------------------------
    # Aturan tanggal khusus gudang transit
    #   - Transfer Internal (Masuk/Keluar) : actual_date
    #   - Penerimaan, Pengiriman, Repack, Opname, dll : scheduled_date
    #   - Move tanpa picking : date move
    # ------------------------------------------------------------------
    def _is_internal_transfer(self, move):
        if move.picking_id.picking_type_id.code != 'internal':
            return False
        # Repack & Opname (field dari modul lain) tetap mengikuti scheduled_date
        return not any(
            name in move._fields and move[name]
            for name in ('is_opname', 'opname_line_id', 'repack_line_id', 'repack_output_id')
        )

    def _effective_date(self, move):
        """Tanggal move dihitung ke stok transit; False = belum masuk/keluar."""
        if not move.picking_id:
            return move.date
        if self._is_internal_transfer(move):
            return move.picking_id.actual_date
        return move.picking_id.scheduled_date

    def _get_transit_moves(self, warehouse, end_max_date, extra_domain=None):
        """Return (move masuk, move keluar) gudang transit s/d end_max_date."""
        # NB: operator 'not child_of' tidak ada di domain Odoo, jadi pakai id lokasi
        wh_loc_ids = self.env['stock.location'].search(
            [('id', 'child_of', warehouse.view_location_id.id)]).ids
        Move = self.env['stock.move']
        # Pra-filter saja; tanggal yang dipakai ditentukan _effective_date()
        base_domain = (extra_domain or []) + [
            ('state', 'in', ['waiting', 'confirmed', 'partially_available', 'assigned', 'done']),
            '|', '|',
            ('picking_id.actual_date', '<=', end_max_date),
            ('picking_id.scheduled_date', '<=', end_max_date),
            '&', ('picking_id', '=', False), ('date', '<=', end_max_date),
        ]

        def _counted(move):
            eff = self._effective_date(move)
            return bool(eff) and eff <= end_max_date

        incoming = Move.search(base_domain + [
            ('location_dest_id', 'in', wh_loc_ids),
            ('location_id', 'not in', wh_loc_ids),
        ]).filtered(_counted)
        outgoing = Move.search(base_domain + [
            ('location_id', 'in', wh_loc_ids),
            ('location_dest_id', 'not in', wh_loc_ids),
        ]).filtered(_counted)
        return incoming, outgoing

    def _get_transit_products(self, warehouse, end_max_date):
        """Daftar (product, owner) yang pernah masuk ke gudang transit."""
        incoming = self._get_transit_moves(warehouse, end_max_date)[0]
        no_owner = self.env['res.partner']
        owners = {}  # product -> recordset owner
        for move in incoming:
            owner = (move.owner_id
                     or move.move_line_ids.mapped('owner_id')
                     or move.picking_id.owner_id)
            owners[move.product_id] = owners.get(move.product_id, no_owner) | owner

        result = []
        for product, partners in owners.items():
            if not partners:
                # Transfer tanpa owner: pakai owner dari penerimaan produk ini,
                # hanya jika ownernya cuma satu
                received = self.env['stock.move'].search([
                    ('product_id', '=', product.id),
                    ('picking_id.picking_type_code', '=', 'incoming'),
                    ('state', 'not in', ['draft', 'cancel']),
                    ('owner_id', '!=', False),
                ]).mapped('owner_id')
                partners = received if len(received) == 1 else no_owner
            result += [(product, partner) for partner in partners] or [(product, no_owner)]
        return result

    def _get_stock_qty(self, product, warehouse, end_max_date):
        if not self._is_transit_warehouse(warehouse):
            return product.with_context(
                warehouse_id=warehouse.id, to_date=end_max_date
            ).virtual_available

        incoming, outgoing = self._get_transit_moves(
            warehouse, end_max_date, [('product_id', '=', product.id)])

        def _sum_qty(moves):
            total = 0.0
            for m in moves:
                qty = m.quantity if m.state == 'done' else m.product_uom_qty
                total += m.product_uom._compute_quantity(qty, product.uom_id)
            return total

        return _sum_qty(incoming) - _sum_qty(outgoing)

    def _get_fuel_variant_values(self, product):
        """
        return:
        design_name, kg_per_box, cont_value
        """

        box_name = product.name
        kg_per_box = 1
        cont_value = 0.0

        # === FIELD PRIORITY ===
        if getattr(product, 'kg_per_box', 0):
            kg_per_box = product.kg_per_box

        if getattr(product, 'cont_value', 0):
            cont_value = product.cont_value

        # === ATTRIBUTE FALLBACK ===
        for val in product.product_template_attribute_value_ids:
            val_name = val.name.upper()

            # Ambil ANGKA sebelum / diikuti KG
            if 'KG' in val_name:
                match = re.search(r'(\d+(\.\d+)?)\s*KG', val_name)
                if match:
                    kg_per_box = float(match.group(1))

            # Ambil angka murni (CONT biasanya angka saja)
            match_cont = re.search(r'\b(\d{3,})\b', val_name)
            if match_cont:
                cont_value = float(match_cont.group(1))

        # === DESIGN NAME ===
        if kg_per_box:
            design_name = f"{box_name} {int(kg_per_box)} KG"
        else:
            design_name = box_name

        return design_name, kg_per_box, cont_value
    
    def _get_scrap_variant_label(self, product):
        match = re.search(r'(\d+)\s*KG', (product.name or '').upper())
        if match:
            return f"KRG {match.group(1)} KG"
        return None

    
    def _get_cont_capacity(self, product):
        cont_attr = product.product_template_attribute_value_ids.filtered(
            lambda v: 'cont' in v.attribute_id.name.lower()
        )
        if cont_attr:
            try:
                return float(cont_attr[0].name)
            except:
                return 0
        return 0
    
    def _get_grade(self, product):
        grade_attr = product.product_template_attribute_value_ids.filtered(
            lambda v: 'grade' in v.attribute_id.name.lower()
        )
        if grade_attr:
            return grade_attr[0].name
        return None
    
    def _get_grade_value(self, product):
        for val in product.product_template_attribute_value_ids:
            if 'grade' in val.attribute_id.name.lower():
                match = re.search(r'(\d+)', val.name)
                if match:
                    return float(match.group(1))
        return 0.0