// ?mock=1 data for onboarding, the profile chip and the post-task suggestions card.
import type {OnboardingState, SuggestionsView} from './onboardingTypes';

const AT = '2026-12-03T06:30:00Z';

export const onboardingState: OnboardingState = {
  buyer_id: 'buyer-onboarding-demo',
  steps: [
    {step: 'about_you', status: 'complete', required_before_payment: false, skippable: true, updated_at: AT,
      data: {name: 'Demo host', city: 'Bengaluru', household_size: 3, dietary: {vegetarian: false, eggless: true, allergies: []}}},
    {step: 'taste', status: 'complete', required_before_payment: false, skippable: true, updated_at: AT,
      data: {favourite_flavours: ['chocolate'], preferred_stores: [], preferred_brands: [], avoid_items: [], price_sensitivity: 'balanced'}},
    {step: 'delivery', status: 'pending', required_before_payment: false, skippable: true, updated_at: null, data: null},
    {step: 'guardrails', status: 'complete', required_before_payment: true, skippable: false, updated_at: AT,
      data: {party_budget_paise: 600000, per_item_cap_paise: 300000, approval_mode: 'approve_final', payment_mode: 'test',
        per_order_cap_paise: 300000, monthly_cap_paise: 1200000}},
    {step: 'payment', status: 'pending', required_before_payment: false, skippable: true, updated_at: null, data: null},
  ],
  flow: ['about', 'taste', 'stores', 'guardrails', 'payment'], missing: ['stores', 'payment'], reconnect: [],
  payment: {customer: false, status: 'pending', method_saved: false, skippable: true, updated_at: null},
  delivery: {
    state: 'not_linked', linked: false,
    providers: {
      zepto: {state: 'not_linked', connected: false, address_selected: false, address_ref_current: false},
      instamart: {state: 'not_linked', connected: false, address_selected: false, address_ref_current: false},
    },
  },
  ready_for_payment: true, missing_for_payment: [],
  hard_constraints: {scope: 'food', dietary: ['eggless'], allergens: [], avoid: [], source: 'onboarding'},
  weights: {semantic: .35, price_fit: .25, reputation: .15, preference_match: .15, responsiveness: .10},
  preferences: {flavour: 'chocolate'},
};

/** What the mock "basket" has once linked: Zepto connected with a saved address, Instamart not. */
export const linkedDelivery: OnboardingState['delivery'] = {
  state: 'linked', linked: true, linked_at: AT,
  providers: {
    zepto: {state: 'reviewed', connected: true, address_selected: true, address_ref_current: false},
    instamart: {state: 'disconnected', connected: false, address_selected: false, address_ref_current: false},
  },
};

export const suggestions = (taskId: string): SuggestionsView => ({
  task_id: taskId, answered: false,
  suggestions: [
    {id: 'flavour:red velvet', attribute: 'flavour', value: 'red velvet', evidence: ['deal-1', 'deal-2'],
      title: 'Make red velvet your go-to cake flavour', message: 'You chose red velvet twice'},
    {id: 'dietary:vegetarian', attribute: 'dietary', value: 'vegetarian', evidence: ['deal-2'],
      title: 'Always ask for vegetarian cakes', message: 'This cake was vegetarian'},
  ],
});
