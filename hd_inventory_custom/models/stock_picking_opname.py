# -*- coding: utf-8 -*-
from datetime import datetime, time

import pytz

from odoo import api, models, fields, _
from odoo.exceptions import UserError
from odoo.tools import float_is_zero, float_round
from odoo.tools.misc import formatLang

OPNAME_UOM_STOCK_CATEGORIES = ('LOKAL', 'FUEL', 'SCRAP', 'AVALAN')

PENDING_STATES = ('waiting', 'confirmed', 'assigned', 'partially_available')

OPNAME_TZ = 'Asia/Jakarta'


class StockOpnameLine(models.Model):
    _name = 'stock.opname.line'
    _description = 'Stock Opname Line'
    _order = 'id'

    picking_id = fields.Many2one(
        'stock.picking', string='Picking', ondelete='cascade', index=True)

    product_id = fields.Many2one(
        'product.product', string='Product', required=True,
        domain="[('is_storable', '=', True)]")

    product_uom_category_id = fields.Many2one(
        related='product_id.uom_id.category_id')
    product_uom_id = fields.Many2one(
        'uom.uom', string='Unit', required=True,
        domain="[('category_id', '=', product_uom_category_id)]",
        compute='_compute_product_uom', store=True, readonly=False, precompute=True)

    stock_qty = fields.Float(
        string='Stock', digits='Product Unit of Measure',
        compute='_compute_stock_qty', store=True, readonly=True)

    opname_qty = fields.Float(
        string='Opname', digits='Product Unit of Measure',
        compute='_compute_opname_qty', store=True, readonly=False)

    selisih = fields.Float(
        string='Selisih Nilai', digits='Product Unit of Measure',
        compute='_compute_selisih', store=True)
    selisih_display = fields.Char(string='Selisih', compute='_compute_selisih_display')

    notes = fields.Char(string='Keterangan')

    move_id = fields.Many2one(
        'stock.move', string='Move Opname', readonly=True, copy=False,
        ondelete='set null')
    move_state = fields.Selection(
        related='move_id.state', string='Status Move', readonly=True)

    # ------------------------------------------------------------------
    # COMPUTE
    # ------------------------------------------------------------------
    @api.depends('product_id')
    def _compute_product_uom(self):
        for rec in self:
            rec.product_uom_id = rec.product_id.uom_id

    @api.model
    def _is_uom_based_stock(self, product):
        categ = product.categ_id
        while categ:
            if (categ.name or '').strip().upper() in OPNAME_UOM_STOCK_CATEGORIES:
                return True
            categ = categ.parent_id
        return False

    @api.model
    def _get_opname_cutoff(self, picking):
        tz = pytz.timezone(OPNAME_TZ)
        sched = picking.scheduled_date or fields.Datetime.now()
        local_day = pytz.UTC.localize(sched).astimezone(tz).date()
        end_local = tz.localize(datetime.combine(local_day, time.max))
        return end_local.astimezone(pytz.UTC).replace(tzinfo=None)

    def _get_stock_qty(self):
        self.ensure_one()
        picking = self.picking_id
        product = self.product_id
        uom = self.product_uom_id
        if not (picking and product):
            return 0.0

        location = picking._get_opname_location()
        warehouse = picking.picking_type_id.warehouse_id or location.warehouse_id
        if not (location or warehouse):
            return 0.0

        date = self._get_opname_cutoff(picking)

        if self._is_uom_based_stock(product):
            if warehouse:
                loc_ids = self.env['stock.location'].sudo().search([
                    ('warehouse_id', '=', warehouse.id),
                    ('usage', '=', 'internal'),
                ]).ids
            else:
                loc_ids = self.env['stock.location'].sudo().search(
                    [('id', 'child_of', location.id)]).ids
            return self._get_stock_qty_by_uom(picking, product, uom, loc_ids, date)

        ctx = {'to_date': date}
        if warehouse:
            scope = warehouse.view_location_id
            ctx['warehouse_id'] = warehouse.id
        else:
            scope = location
            ctx['location'] = location.id
        loc_ids = self.env['stock.location'].sudo().search(
            [('id', 'child_of', scope.id)]).ids
        qty = product.with_context(**ctx).virtual_available

        for move in picking.move_ids.filtered(
                lambda m: m.product_id == product and m.state in PENDING_STATES):
            src_in = move.location_id.id in loc_ids
            dst_in = move.location_dest_id.id in loc_ids
            if dst_in and not src_in:
                qty -= move.product_qty
            elif src_in and not dst_in:
                qty += move.product_qty

        if uom and uom != product.uom_id:
            qty = product.uom_id._compute_quantity(qty, uom, round=False)
        return qty

    def _get_stock_qty_by_uom(self, picking, product, uom, loc_ids, date):
        if not uom:
            return 0.0

        base = [
            ('state', 'not in', ('draft', 'cancel')),
            ('product_id', '=', product.id),
            ('product_uom', '=', uom.id),
            ('date', '<=', date),
        ]
        origin_id = picking._origin.id
        if origin_id:
            base.append(('picking_id', '!=', origin_id))

        Move = self.env['stock.move'].sudo()

        def _total(extra):
            domain = base + extra
            done = Move._read_group(
                domain + [('quantity', '>', 0)],
                [], ['quantity:sum'])[0][0] or 0.0
            demand = Move._read_group(
                domain + [('quantity', '=', 0)],
                [], ['product_uom_qty:sum'])[0][0] or 0.0
            return done + demand

        qty_in = _total([
            ('location_dest_id', 'in', loc_ids),
            ('location_id', 'not in', loc_ids)])
        qty_out = _total([
            ('location_id', 'in', loc_ids),
            ('location_dest_id', 'not in', loc_ids)])
        return qty_in - qty_out

    @api.depends('product_id', 'product_uom_id',
                 'picking_id.scheduled_date', 'picking_id.location_id',
                 'picking_id.location_dest_id', 'picking_id.picking_type_id')
    def _compute_stock_qty(self):
        for rec in self:
            if rec.picking_id.state == 'done':
                rec.stock_qty = rec.stock_qty
            else:
                rec.stock_qty = rec._get_stock_qty()

    @api.depends('product_id', 'product_uom_id')
    def _compute_opname_qty(self):
        for rec in self:
            rec.opname_qty = rec.stock_qty

    @api.depends('stock_qty', 'opname_qty', 'product_uom_id')
    def _compute_selisih(self):
        for rec in self:
            rounding = rec.product_uom_id.rounding or 0.01
            rec.selisih = float_round(rec.stock_qty - rec.opname_qty, precision_rounding=rounding)

    @api.depends('selisih')
    def _compute_selisih_display(self):
        digits = self.env['decimal.precision'].precision_get('Product Unit of Measure')
        for rec in self:
            text = formatLang(self.env, abs(rec.selisih), digits=digits)
            rec.selisih_display = '(%s)' % text if rec.selisih < 0 else text

    # ------------------------------------------------------------------
    # CRUD
    # ------------------------------------------------------------------
    def _check_editable(self):
        for rec in self:
            picking = rec.picking_id
            if picking and picking.state == 'done':
                raise UserError(_(
                    "Tidak bisa mengubah/menghapus Opname Line karena "
                    "picking %s sudah Selesai (Done)."
                ) % picking.name)

    @api.model_create_multi
    def create(self, vals_list):
        records = super().create(vals_list)
        records._check_editable()
        if not self.env.context.get('opname_sync_skip'):
            records._sync_move()
        return records

    def write(self, vals):
        if not self.env.context.get('opname_sync_skip'):
            self._check_editable()
        res = super().write(vals)
        if not self.env.context.get('opname_sync_skip'):
            self._sync_move()
        return res

    def unlink(self):
        self._check_editable()
        moves = self.mapped('move_id').filtered(lambda m: m.exists())
        res = super().unlink()
        moves._opname_cleanup_move()
        return res

    # ------------------------------------------------------------------
    # SYNC MOVE
    # ------------------------------------------------------------------
    def _refresh_stock_qty(self):
        for rec in self.filtered(lambda r: r.picking_id.state not in ('done', 'cancel')):
            rec.with_context(opname_sync_skip=True).write({
                'stock_qty': rec._get_stock_qty(),
            })
        self._sync_move()

    def _get_inventory_location(self):
        self.ensure_one()
        company = self.picking_id.company_id
        location = self.product_id.with_company(company).property_stock_inventory
        if not location:
            location = self.env['stock.location'].search([
                ('usage', '=', 'inventory'),
                ('company_id', 'in', [company.id, False]),
            ], limit=1)
        if not location:
            raise UserError(_("Lokasi Inventory Adjustment tidak ditemukan!"))
        return location

    def _sync_move(self):
        Move = self.env['stock.move'].sudo()

        for rec in self:
            picking = rec.picking_id
            move = rec.move_id
            if move and not move.exists():
                move = Move.browse()

            if not picking or not rec.product_id:
                continue
            if move and move.state == 'done':
                continue

            uom = rec.product_uom_id or rec.product_id.uom_id
            diff = rec.opname_qty - rec.stock_qty

            if float_is_zero(diff, precision_rounding=uom.rounding):
                if move and move.state not in ('done', 'cancel'):
                    move._opname_cleanup_move()
                    rec.with_context(opname_sync_skip=True).write({'move_id': False})
                continue

            stock_loc = picking._get_opname_location()
            if not stock_loc:
                raise UserError(_("Lokasi internal untuk Opname tidak ditemukan. Periksa Picking Type / lokasi picking."))
            inv_loc = rec._get_inventory_location()
            if diff > 0:
                src, dst, qty = inv_loc, stock_loc, diff
            else:
                src, dst, qty = stock_loc, inv_loc, -diff

            vals = {
                'name': _("Opname - %s") % rec.product_id.display_name,
                'picking_id': picking.id,
                'product_id': rec.product_id.id,
                'product_uom': uom.id,
                'product_uom_qty': qty,
                'quantity': qty,
                'location_id': src.id,
                'location_dest_id': dst.id,
                'company_id': picking.company_id.id,
                'notes': rec.notes,
                'is_opname': True,
                'opname_line_id': rec.id,
            }

            if move and move.state != 'cancel' and (
                move.location_id != src
                or move.location_dest_id != dst
                or move.product_id != rec.product_id
            ):
                move._opname_cleanup_move()
                move = Move.browse()

            if move and move.state != 'cancel':
                move.write(vals)
            else:
                new_move = Move.create(vals)
                if new_move.state == 'draft' and picking.state not in ('draft', 'cancel', 'done'):
                    new_move._action_confirm()
                rec.with_context(opname_sync_skip=True).write({'move_id': new_move.id})


class StockMove(models.Model):
    _inherit = 'stock.move'

    is_opname = fields.Boolean(
        string='Is Opname', default=False, copy=False, index=True)
    opname_line_id = fields.Many2one(
        'stock.opname.line', string='Opname Line',
        ondelete='set null', copy=False, index='btree_not_null')

    def _prepare_merge_moves_distinct_fields(self):
        distinct_fields = super()._prepare_merge_moves_distinct_fields()
        return distinct_fields + ['opname_line_id', 'is_opname']

    def _opname_cleanup_move(self):
        for move in self:
            if not move.exists() or move.state == 'done':
                continue
            if move.state != 'draft':
                move.sudo()._action_cancel()
            move.sudo().unlink()


class StockMoveLine(models.Model):
    _inherit = 'stock.move.line'

    is_opname = fields.Boolean(
        string='Is Opname', related='move_id.is_opname', store=True, index=True)


class StockPicking(models.Model):
    _inherit = 'stock.picking'

    opname_line_ids = fields.One2many(
        'stock.opname.line', 'picking_id', string='Opname Lines')
    has_opname = fields.Boolean(
        string='Has Opname', compute='_compute_has_opname', store=True)

    @api.depends('opname_line_ids')
    def _compute_has_opname(self):
        for picking in self:
            picking.has_opname = bool(picking.opname_line_ids)

    def write(self, vals):
        res = super().write(vals)
        if {'location_id', 'location_dest_id', 'scheduled_date', 'picking_type_id'} & set(vals):
            self.filtered('opname_line_ids').action_opname_resync()
        return res

    def button_validate(self):
        self.filtered('opname_line_ids').action_opname_resync()
        return super().button_validate()

    def _get_opname_location(self):
        self.ensure_one()
        picking_type = self.picking_type_id
        candidates = [self.location_dest_id, self.location_id]
        if picking_type.code == 'outgoing':
            candidates.reverse()
        for loc in candidates:
            if loc and loc.usage == 'internal':
                return loc
        if picking_type.warehouse_id.lot_stock_id:
            return picking_type.warehouse_id.lot_stock_id
        for loc in (picking_type.default_location_dest_id, picking_type.default_location_src_id):
            if loc and loc.usage == 'internal':
                return loc
        return self.env['stock.location']

    def action_opname_resync(self):
        for picking in self.filtered(lambda p: p.state not in ('done', 'cancel')):
            picking.opname_line_ids._refresh_stock_qty()
        return True

    def action_opname_refresh_stock(self):
        return self.action_opname_resync()