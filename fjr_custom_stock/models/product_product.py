from odoo import models, fields, api, _

class ProductProduct(models.Model):
    _inherit = 'product.product'

    #----------------------------------------------------------
    # Fields
    #----------------------------------------------------------
    
    def _compute_quantities_dict(self, lot_id, owner_id, package_id, from_date=False, to_date=False):
        if self.env.user.allowed_warehouse_ids and not self._context.get('warehouse_id'):
            self = self.with_context(warehouse_id=self.env.user.allowed_warehouse_ids.ids)
        return super(ProductProduct, self)._compute_quantities_dict(lot_id, owner_id, package_id, from_date=from_date, to_date=to_date)

class StockForecasted(models.AbstractModel):
    _inherit = 'stock.forecasted_product_product'

    def _prepare_report_line(self, quantity, move_out=None, move_in=None,
                             replenishment_filled=True, product=False,
                             reserved_move=False, in_transit=False, read=True):

        if move_out:
            move_out = move_out.sudo()
        if move_in:
            move_in = move_in.sudo()
        if reserved_move:
            reserved_move = reserved_move.sudo()
        
        return super()._prepare_report_line(
            quantity,
            move_out=move_out,
            move_in=move_in,
            replenishment_filled=replenishment_filled,
            product=product,
            reserved_move=reserved_move,
            in_transit=in_transit,
            read=read,
        )