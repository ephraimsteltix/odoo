import logging
import requests
from odoo import models, api, fields

_logger = logging.getLogger(__name__)

AC_API_URL   = 'https://steltix.api-us1.com/api/3'
AC_API_KEY   = '4a20d3f072faf86f6fd00801609c32bdd21521340d8cb1ea9c2feb4408680e64f7405825'
AC_PIPELINE  = 42
AC_OWNER     = 23
AC_FIELD_OFFERING   = 7
AC_FIELD_CLOSE_DATE = 2


class CrmLead(models.Model):
    _inherit = 'crm.lead'

    x_activecampaign_deal_id = fields.Char(
        string='ActiveCampaign Deal ID',
        readonly=True,
    )

    # -------------------------------------------------------------------------
    # Stage mapping
    # -------------------------------------------------------------------------

    def _get_ac_stage_mapping(self):
        """
        Map Odoo stage → AC dealStatus and AC dealStage ID.

        dealStatus:  0 = open  |  1 = won  |  2 = lost
        dealStage:   AC pipeline stage IDs

        Odoo Stage                  dealStatus  dealStage
        ─────────────────────────────────────────────────
        Campaign Initiatives            0          222
        In Discussion                   0          222
        Scoping                         0          222
        Budgeting                       0          222
        On Hold                         0          222
        Proposal                        0          223
        Pref Supplier / Purchasing      0          223
        Won pending contract            1          220
        Won                             1          220
        Lost                            2          None
        """
        stage = self.stage_id.name

        LOST_STAGES = {'Lost'}
        WON_STAGES  = {'Won', 'Won pending contract'}
        STAGE_223   = {'Proposal', 'Pref Supplier / Purchasing'}

        if stage in LOST_STAGES:
            return 2, None
        elif stage in WON_STAGES:
            return 1, 220
        else:
            return 0, 223 if stage in STAGE_223 else 222

    # -------------------------------------------------------------------------
    # Payload
    # -------------------------------------------------------------------------

    def _get_ac_payload(self):
        """
        Map Odoo opportunity fields to ActiveCampaign deal fields.

        Odoo field                  → AC deal field
        ─────────────────────────────────────────────────────────────────
        name                        → deal.title
        partner_id.name             → deal.org / deal.account
        user_id.name                → deal.owner
        description                 → deal.description
        date_deadline               → deal.forecastedCloseDate (customFieldId=2)
        stage_id                    → deal.status + deal.stage
        probability                 → deal.winProbability
        expected_revenue            → deal.value (* 100)
        x_activecampaign_deal_id    → deal.id (used in PUT / DELETE)
        tag_ids                     → deal.offering (customFieldId=7)
        company_id.currency_id.name → deal.currency
        team_id.name                → deal.group
        """
        deal_status, deal_stage = self._get_ac_stage_mapping()
        return {
            'name':                     self.name,
            'partner_id':               self.partner_id.name,
            'user_id':                  self.user_id.name,
            'description':              self.description,
            'date_deadline':            str(self.date_deadline) if self.date_deadline else None,
            'stage_id':                 self.stage_id.name,
            'deal_status':              deal_status,
            'deal_stage':               deal_stage,
            'probability':              self.probability,
            'expected_revenue':         self.expected_revenue,
            'x_activecampaign_deal_id': self.x_activecampaign_deal_id,
            'tag_ids':                  ', '.join(self.tag_ids.mapped('name')),
            'currency':                 self.company_id.currency_id.name if self.company_id else None,
            'team_id':                  self.team_id.name if self.team_id else None,
        }

    # -------------------------------------------------------------------------
    # AC API helpers
    # -------------------------------------------------------------------------

    def _ac_headers(self):
        return {
            'Api-Token': AC_API_KEY,
            'Content-Type': 'application/json',
        }

    def _get_ac_account_id(self, company_name):
        """Search AC for an account by company name. Returns ID or None."""
        try:
            response = requests.get(
                f'{AC_API_URL}/accounts',
                params={'search': company_name},
                headers=self._ac_headers(),
            )
            if response.status_code == 200:
                accounts = response.json().get('accounts', [])
                if accounts:
                    return accounts[0]['id']
            _logger.error('[ActiveCampaign] Account not found for: %s', company_name)
            return None
        except Exception as e:
            _logger.error('[ActiveCampaign] Error fetching account: %s', str(e))
            return None

    def _create_ac_account(self, company_name):
        """Create a new AC account. Returns ID or None."""
        try:
            response = requests.post(
                f'{AC_API_URL}/accounts',
                json={'account': {'name': company_name}},
                headers=self._ac_headers(),
            )
            if response.status_code == 201:
                return response.json()['account']['id']
            _logger.error('[ActiveCampaign] Account creation failed: %s', response.text)
            return None
        except Exception as e:
            _logger.error('[ActiveCampaign] Error creating account: %s', str(e))
            return None

    def _resolve_ac_account(self, company_name):
        """Get existing AC account or create one. Returns ID or None."""
        account_id = self._get_ac_account_id(company_name)
        if not account_id:
            _logger.info('[ActiveCampaign] Account not found — creating: %s', company_name)
            account_id = self._create_ac_account(company_name)
        return account_id

    def _create_ac_deal(self, account_id):
        """POST the deal to AC. Returns (deal_id, deal_stage) or (None, None)."""
        deal_status, deal_stage = self._get_ac_stage_mapping()
        try:
            deal_data = {
                'deal': {
                    'title':           self.name,
                    'value':           int((self.expected_revenue or 0) * 100),
                    'currency':        self.company_id.currency_id.name if self.company_id else 'ZAR',
                    'group':           AC_PIPELINE,
                    'org':             self.partner_id.name,
                    'owner':           AC_OWNER,
                    'status':          deal_status,
                    'description':     self.description or '',
                    'winProbability':  self.probability,
                    'account':         account_id,
                    'contact':         None,
                }
            }
            response = requests.post(
                f'{AC_API_URL}/deals',
                json=deal_data,
                headers=self._ac_headers(),
            )
            if response.status_code in (200, 201):
                deal_id = response.json()['deal']['id']
                _logger.info('[ActiveCampaign] Deal created: %s', deal_id)
                return deal_id, deal_stage
            _logger.error('[ActiveCampaign] Deal creation failed: %s', response.text)
            return None, None
        except Exception as e:
            _logger.error('[ActiveCampaign] Error creating deal: %s', str(e))
            return None, None

    def _set_ac_custom_field(self, deal_id, field_id, value):
        """POST a custom field value on an AC deal."""
        try:
            response = requests.post(
                f'{AC_API_URL}/dealCustomFieldData',
                json={
                    'dealCustomFieldDatum': {
                        'dealId':        deal_id,
                        'customFieldId': field_id,
                        'fieldValue':    value,
                    }
                },
                headers=self._ac_headers(),
            )
            if response.status_code not in (200, 201):
                _logger.error(
                    '[ActiveCampaign] Custom field %s update failed: %s',
                    field_id, response.text,
                )
        except Exception as e:
            _logger.error('[ActiveCampaign] Error setting custom field %s: %s', field_id, str(e))

    def _update_ac_deal_stage(self, deal_id, stage_id):
        """PUT the pipeline stage on an AC deal."""
        if not stage_id:
            return
        try:
            response = requests.put(
                f'{AC_API_URL}/deals/{deal_id}',
                json={'deal': {'stage': stage_id}},
                headers=self._ac_headers(),
            )
            if response.status_code != 200:
                _logger.error('[ActiveCampaign] Stage update failed: %s', response.text)
        except Exception as e:
            _logger.error('[ActiveCampaign] Error updating stage: %s', str(e))

    def _save_ac_deal_id(self, deal_id):
        """Write the AC deal ID back to the Odoo opportunity."""
        self.sudo().write({'x_activecampaign_deal_id': str(deal_id)})

    # -------------------------------------------------------------------------
    # Orchestrator
    # -------------------------------------------------------------------------

    def _sync_create_to_ac(self):
        """
        Full deal creation flow mirroring the NetSuite scheduled script:
        1. Resolve company name from partner
        2. Get or create AC account
        3. POST deal to AC
        4. POST offering custom field (customFieldId=7)
        5. POST close date custom field (customFieldId=2)
        6. PUT pipeline stage
        7. Save AC deal ID back to Odoo
        """
        company_name = self.partner_id.name
        if not company_name:
            _logger.warning(
                '[ActiveCampaign] Opportunity %s has no company — skipping sync', self.id,
            )
            return

        # Step 2: resolve AC account
        account_id = self._resolve_ac_account(company_name)
        if not account_id:
            _logger.error(
                '[ActiveCampaign] Could not resolve AC account for opportunity %s — aborting', self.id,
            )
            return

        # Step 3: create deal
        deal_id, deal_stage = self._create_ac_deal(account_id)
        if not deal_id:
            return

        # Step 4: offering custom field
        offering = ', '.join(self.tag_ids.mapped('name'))
        if offering:
            self._set_ac_custom_field(deal_id, AC_FIELD_OFFERING, offering)

        # Step 5: close date custom field
        if self.date_deadline:
            self._set_ac_custom_field(
                deal_id,
                AC_FIELD_CLOSE_DATE,
                str(self.date_deadline),
            )

        # Step 6: pipeline stage
        self._update_ac_deal_stage(deal_id, deal_stage)

        # Step 7: save AC deal ID back to Odoo
        self._save_ac_deal_id(deal_id)

        _logger.info(
            '[ActiveCampaign] Opportunity %s successfully synced → AC deal %s', self.id, deal_id,
        )

    def _update_ac_deal(self, deal_id, account_id):
        """PUT the deal to AC. Returns (True, deal_stage) on success or (False, None) on failure."""
        deal_status, deal_stage = self._get_ac_stage_mapping()
        try:
            deal_data = {
                'deal': {
                    'title':          self.name,
                    'value':          int((self.expected_revenue or 0) * 100),
                    'currency':       self.company_id.currency_id.name if self.company_id else 'ZAR',
                    'org':            self.partner_id.name,
                    'owner':          AC_OWNER,
                    'status':         deal_status,
                    'description':    self.description or '',
                    'winProbability': self.probability,
                    'account':        account_id,
                    'contact':        None,
                }
            }
            response = requests.put(
                f'{AC_API_URL}/deals/{deal_id}',
                json=deal_data,
                headers=self._ac_headers(),
            )
            if response.status_code in (200, 201):
                _logger.info('[ActiveCampaign] Deal updated: %s', deal_id)
                return True, deal_stage
            _logger.error('[ActiveCampaign] Deal update failed: %s', response.text)
            return False, None
        except Exception as e:
            _logger.error('[ActiveCampaign] Error updating deal: %s', str(e))
            return False, None

    def _sync_update_to_ac(self):
        """
        Full deal update flow mirroring the NetSuite scheduled script edit path:
        - If AC deal ID exists on the record → update the existing AC deal
        - If no AC deal ID → fall back to create (same as NetSuite)

        Update steps:
        1. Resolve company name from partner
        2. Get or create AC account
        3. PUT deal to AC
        4. POST offering custom field (customFieldId=7)
        5. POST close date custom field (customFieldId=2)
        6. PUT pipeline stage
        """
        company_name = self.partner_id.name
        if not company_name:
            _logger.warning(
                '[ActiveCampaign] Opportunity %s has no company — skipping sync', self.id,
            )
            return

        # Step 2: resolve AC account
        account_id = self._resolve_ac_account(company_name)
        if not account_id:
            _logger.error(
                '[ActiveCampaign] Could not resolve AC account for opportunity %s — aborting', self.id,
            )
            return

        ac_deal_id = self.x_activecampaign_deal_id

        if ac_deal_id:
            # AC deal exists → update it
            success, deal_stage = self._update_ac_deal(ac_deal_id, account_id)
            if not success:
                return

            # Step 4: offering custom field
            offering = ', '.join(self.tag_ids.mapped('name'))
            if offering:
                self._set_ac_custom_field(ac_deal_id, AC_FIELD_OFFERING, offering)

            # Step 5: close date custom field
            if self.date_deadline:
                self._set_ac_custom_field(
                    ac_deal_id,
                    AC_FIELD_CLOSE_DATE,
                    str(self.date_deadline),
                )

            # Step 6: pipeline stage
            self._update_ac_deal_stage(ac_deal_id, deal_stage)

            _logger.info(
                '[ActiveCampaign] Opportunity %s updated → AC deal %s', self.id, ac_deal_id,
            )

        else:
            # No AC deal ID — fall back to create
            _logger.info(
                '[ActiveCampaign] Opportunity %s has no AC deal ID — falling back to create', self.id,
            )
            self._sync_create_to_ac()

    # -------------------------------------------------------------------------
    # ORM hooks
    # -------------------------------------------------------------------------

    @api.model_create_multi
    def create(self, vals_list):
        records = super().create(vals_list)
        for rec in records:
            if rec.type == 'opportunity':
                _logger.info(
                    '[ActiveCampaign] CREATE opportunity | payload: %s',
                    rec._get_ac_payload(),
                )
                try:
                    rec._sync_create_to_ac()
                except Exception as e:
                    _logger.error(
                        '[ActiveCampaign] Sync failed for opportunity %s: %s', rec.id, str(e),
                    )
        return records

    def write(self, vals):
        result = super().write(vals)
        # skip sync when the only field written is the AC deal ID itself
        # (written back by _save_ac_deal_id after create — must not trigger update)
        if set(vals.keys()) == {'x_activecampaign_deal_id'}:
            return result
        for rec in self:
            if rec.type == 'opportunity':
                _logger.info(
                    '[ActiveCampaign] UPDATE opportunity | changed_fields: %s | payload: %s',
                    list(vals.keys()),
                    rec._get_ac_payload(),
                )
                try:
                    rec._sync_update_to_ac()
                except Exception as e:
                    _logger.error(
                        '[ActiveCampaign] Update sync failed for opportunity %s: %s', rec.id, str(e),
                    )
        return result

    def unlink(self):
        payloads = [
            rec._get_ac_payload()
            for rec in self
            if rec.type == 'opportunity'
        ]
        result = super().unlink()
        for payload in payloads:
            _logger.info(
                '[ActiveCampaign] DELETE opportunity | payload: %s',
                payload,
            )
        return result
