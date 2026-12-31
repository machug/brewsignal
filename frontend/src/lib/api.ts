// API helper functions for BrewSignal

import { getAccessToken } from '$lib/supabase';
import { config } from '$lib/config';

const BASE_URL = '/api';

/**
 * Authenticated fetch wrapper
 * Adds Authorization header with Supabase JWT when user is authenticated
 */
export async function authFetch(url: string, options: RequestInit = {}): Promise<Response> {
	const headers = new Headers(options.headers);

	// Add auth token if available (works in both local and cloud modes)
	if (config.authEnabled) {
		const token = await getAccessToken();
		if (token) {
			headers.set('Authorization', `Bearer ${token}`);
		}
	}

	return fetch(url, { ...options, headers });
}

export interface HistoricalReading {
	id: number;
	timestamp: string;
	sg_raw: number | null;
	sg_calibrated: number | null;
	temp_raw: number | null;
	temp_calibrated: number | null;
	rssi: number | null;
	status?: string; // 'valid', 'invalid', 'uncalibrated', 'incomplete'
	// Battery (GravityMon/iSpindel)
	battery_percent?: number | null;
	// ML fields
	sg_filtered?: number | null;
	temp_filtered?: number | null;
	confidence?: number | null;
	sg_rate?: number | null;
	temp_rate?: number | null;
	is_anomaly?: boolean;
	anomaly_score?: number | null;
	anomaly_reasons?: string | null;
}

export interface TimeRangeOption {
	label: string;
	hours: number;
}

export const TIME_RANGES: TimeRangeOption[] = [
	{ label: '1H', hours: 1 },
	{ label: '6H', hours: 6 },
	{ label: '24H', hours: 24 },
	{ label: '7D', hours: 168 },
	{ label: '30D', hours: 720 },
	{ label: 'All', hours: 0 }
];

export async function fetchReadings(
	deviceId: string,
	hours?: number,
	batchId?: number
): Promise<HistoricalReading[]> {
	const params = new URLSearchParams();
	params.append('limit', '5000');
	if (hours !== undefined && hours > 0) {
		params.append('hours', String(hours));
	}
	if (batchId !== undefined) {
		params.append('batch_id', String(batchId));
	}
	const response = await authFetch(`${BASE_URL}/devices/${deviceId}/readings?${params}`);
	if (!response.ok) {
		throw new Error(`Failed to fetch readings: ${response.statusText}`);
	}
	return response.json();
}

export async function fetchBatchReadings(
	batchId: number,
	hours?: number
): Promise<HistoricalReading[]> {
	const params = new URLSearchParams();
	params.append('limit', '5000');
	if (hours !== undefined && hours > 0) {
		params.append('hours', String(hours));
	}
	const response = await authFetch(`${BASE_URL}/batches/${batchId}/readings?${params}`);
	if (!response.ok) {
		throw new Error(`Failed to fetch batch readings: ${response.statusText}`);
	}
	return response.json();
}

export async function updateTiltBeerName(tiltId: string, beerName: string): Promise<void> {
	const response = await authFetch(`${BASE_URL}/tilts/${tiltId}`, {
		method: 'PUT',
		headers: { 'Content-Type': 'application/json' },
		body: JSON.stringify({ beer_name: beerName })
	});
	if (!response.ok) {
		throw new Error(`Failed to update tilt: ${response.statusText}`);
	}
}

export interface AmbientHistoricalReading {
	id: number;
	timestamp: string;
	temperature: number | null;
	humidity: number | null;
}

export async function fetchAmbientHistory(hours: number = 24): Promise<AmbientHistoricalReading[]> {
	const response = await authFetch(`${BASE_URL}/ambient/history?hours=${hours}`);
	if (!response.ok) {
		throw new Error('Failed to fetch ambient history');
	}
	return response.json();
}

export interface ChamberHistoricalReading {
	id: number;
	timestamp: string;
	temperature: number | null;
	humidity: number | null;
}

export async function fetchChamberHistory(hours: number = 24): Promise<ChamberHistoricalReading[]> {
	const response = await authFetch(`${BASE_URL}/chamber/history?hours=${hours}`);
	if (!response.ok) {
		throw new Error('Failed to fetch chamber history');
	}
	return response.json();
}

// ============================================================================
// Batch Types & API
// ============================================================================

export interface MLPredictions {
	available: boolean;
	predicted_fg?: number;
	predicted_og?: number;
	fg_source?: 'recipe' | 'readings';  // recipe = recipe/yeast value, not yet a forecast
	estimated_completion?: string;
	hours_to_completion?: number;  // Blended estimate (linear/curve blend)
	hours_to_target_linear?: number;  // Linear extrapolation to recipe target
	curve_hours_to_completion?: number;  // Curve-fit prediction to plateau
	confidence?: number;  // Confidence in curve prediction (0-1)
	model_type?: string;
	r_squared?: number;
	num_readings?: number;
	error?: string;
	reason?: string;
}

export async function fetchBatchPredictions(
	batchId: number,
	model: string = 'auto'
): Promise<MLPredictions> {
	const params = new URLSearchParams();
	if (model && model !== 'auto') {
		params.append('model', model);
	}
	const queryString = params.toString();
	const url = queryString
		? `${BASE_URL}/batches/${batchId}/predictions?${queryString}`
		: `${BASE_URL}/batches/${batchId}/predictions`;

	const response = await authFetch(url);
	if (!response.ok) {
		throw new Error(`Failed to fetch batch predictions: ${response.statusText}`);
	}
	return response.json();
}

/**
 * Reload ML predictions from database history
 */
export async function reloadBatchPredictions(batchId: number): Promise<{ success: boolean; readings_loaded: number; message: string }> {
	const response = await authFetch(`${BASE_URL}/batches/${batchId}/reload-predictions`, {
		method: 'POST'
	});
	if (!response.ok) {
		const error = await response.json().catch(() => ({ detail: response.statusText }));
		throw new Error(error.detail || 'Failed to reload predictions');
	}
	return response.json();
}

export type BatchStatus = 'planning' | 'brewing' | 'fermenting' | 'conditioning' | 'completed' | 'archived';

export interface FermentableResponse {
	id: number;
	name: string;
	type?: string;
	amount_kg?: number;
	yield_percent?: number;
	color_lovibond?: number;
	origin?: string;
	supplier?: string;
}

export interface HopResponse {
	id: number;
	name: string;
	origin?: string;
	form?: string;
	alpha_acid_percent?: number;
	beta_acid_percent?: number;
	amount_grams?: number;
	// Extract-mode fields (Abstrax Quantum-style hop extracts). When
	// is_extract is true the hop is dosed by volume (amount_ml) on the
	// cold side and alpha_acid_percent / boil-time IBU math is skipped.
	is_extract?: boolean;
	amount_ml?: number | null;
	timing?: {
		use?: string;
		duration?: {
			value?: number;
			unit?: string;
		};
		time?: {
			value?: number;
			unit?: string;
		};
		// Hop stand temperature on whirlpool additions (Celsius)
		temperature?: {
			value?: number;
			unit?: string;
		};
	};
	format_extensions?: Record<string, unknown>;
}

export interface YeastResponse {
	id: number;
	name: string;
	lab?: string;
	product_id?: string;
	type?: string;
	attenuation_percent?: number;
	temp_min_c?: number;
	temp_max_c?: number;
	flocculation?: string;
}

// BeerJSON calls yeasts "cultures"
export interface CultureResponse {
	id: number;
	name: string;
	producer?: string;  // BeerJSON name for 'lab'
	product_id?: string;
	type?: string;
	form?: string;
	attenuation_min_percent?: number;
	attenuation_max_percent?: number;
	temp_min_c?: number;
	temp_max_c?: number;
	amount?: number;
	amount_unit?: string;
	timing?: Record<string, any>;
	format_extensions?: Record<string, any>;
}

export interface MiscResponse {
	id: number;
	name: string;
	type?: string;
	use?: string;
	time_min?: number;
	// amount_kg holds the value in amount_unit units (legacy column name)
	amount_kg?: number;
	amount_unit?: string;
	amount_is_weight?: boolean;
	use_for?: string;
	notes?: string;
}

// Mash and fermentation schedule types
export interface MashStepResponse {
	id: number;
	step_number: number;
	name: string;
	type: string;
	temp_c: number;
	time_minutes: number;
	infusion_amount_liters?: number;
	infusion_temp_c?: number;
	ramp_time_minutes?: number;
}

export interface FermentationStepResponse {
	id: number;
	step_number: number;
	type: string;
	temp_c: number;
	time_days: number;
}

export interface WaterProfileResponse {
	id: number;
	profile_type: string;
	name?: string;
	calcium_ppm?: number;
	magnesium_ppm?: number;
	sodium_ppm?: number;
	chloride_ppm?: number;
	sulfate_ppm?: number;
	bicarbonate_ppm?: number;
	ph?: number;
	alkalinity?: number;
}

export interface WaterAdjustmentResponse {
	id: number;
	stage: string;
	volume_liters?: number;
	calcium_sulfate_g?: number;
	calcium_chloride_g?: number;
	magnesium_sulfate_g?: number;
	sodium_bicarbonate_g?: number;
	calcium_carbonate_g?: number;
	calcium_hydroxide_g?: number;
	magnesium_chloride_g?: number;
	sodium_chloride_g?: number;
	acid_type?: string;
	acid_ml?: number;
	acid_concentration_percent?: number;
}

// Stats worked out by the server from the ingredients (the only calculator).
// `assumptions` are plain-English defaults it had to use.
export interface CalculatedStats {
	og: number;
	fg: number;
	abv: number;
	ibu: number;
	srm: number;
	bu_gu: number;
	calories_per_330ml: number;
	color_hex: string;
	assumptions: string[];
}

export interface RecipeResponse {
	id: number;
	name: string;
	author?: string;
	style_id?: string;
	type?: string;
	// Server-calculated stats; null when the recipe has no fermentables.
	// Read these through effectiveStats() in $lib/recipeStats.
	calculated?: CalculatedStats | null;
	// Brewer-declared targets from imported recipes (tilt_ui-ak6).
	target_og?: number;
	target_fg?: number;
	target_abv?: number;
	target_ibu?: number;
	target_srm?: number;
	batch_size_liters?: number;
	boil_size_l?: number;
	boil_time_minutes?: number;
	efficiency_percent?: number;
	mash_temp?: number;
	pre_boil_og?: number;
	carbonation_vols?: number;
	// Yeast info
	yeast_name?: string;
	yeast_lab?: string;
	yeast_product_id?: string;
	yeast_temp_min?: number;
	yeast_temp_max?: number;
	yeast_attenuation?: number;
	notes?: string;
	created_at: string;
	style?: { id: string; name: string; category_number?: string; style_letter?: string };
	format_extensions?: Record<string, unknown>;
	// Ingredient lists (only in detail response)
	fermentables?: FermentableResponse[];
	hops?: HopResponse[];
	cultures?: CultureResponse[];  // BeerJSON uses 'cultures' not 'yeasts'
	miscs?: MiscResponse[];
	// Mash and fermentation schedules
	mash_steps?: MashStepResponse[];
	fermentation_steps?: FermentationStepResponse[];
	// Water chemistry
	water_profiles?: WaterProfileResponse[];
	water_adjustments?: WaterAdjustmentResponse[];
}

// Yeast Strain types
export interface YeastStrainResponse {
	id: number;
	name: string;
	producer?: string;
	product_id?: string;
	type?: string;  // ale, lager, wine, wild, hybrid
	form?: string;  // dry, liquid, slant
	attenuation_low?: number;
	attenuation_high?: number;
	temp_low?: number;  // Celsius
	temp_high?: number;  // Celsius
	alcohol_tolerance?: number;
	flocculation?: string;  // low, medium, high, very_high
	description?: string;
	source: string;
	is_custom: boolean;
	created_at: string;
	updated_at: string;
}

export interface YeastStrainCreate {
	name: string;
	producer?: string;
	product_id?: string;
	type?: string;
	form?: string;
	attenuation_low?: number;
	attenuation_high?: number;
	temp_low?: number;
	temp_high?: number;
	alcohol_tolerance?: number;
	flocculation?: string;
	description?: string;
}

// Hop Variety types
export interface HopVarietyResponse {
	id: number;
	name: string;
	origin?: string;
	alpha_acid_low?: number;
	alpha_acid_high?: number;
	beta_acid_low?: number;
	beta_acid_high?: number;
	purpose?: string;  // bittering, aroma, dual
	aroma_profile?: string;
	substitutes?: string;
	description?: string;
	source: string;
	is_custom: boolean;
	created_at: string;
	updated_at: string;
}

export interface HopVarietyCreate {
	name: string;
	origin?: string;
	alpha_acid_low?: number;
	alpha_acid_high?: number;
	beta_acid_low?: number;
	beta_acid_high?: number;
	purpose?: string;
	aroma_profile?: string;
	substitutes?: string;
	description?: string;
}

export interface HopVarietyFilters {
	origin?: string;
	purpose?: string;
	search?: string;
	is_custom?: boolean;
	limit?: number;
	offset?: number;
}

// Fermentable types (grains, sugars, extracts, adjuncts)
export interface FermentableResponse {
	id: number;
	name: string;
	type?: string; // base, specialty, adjunct, sugar, extract, fruit, other
	origin?: string;
	maltster?: string;
	color_srm?: number;
	potential_sg?: number;
	max_in_batch_percent?: number;
	diastatic_power?: number;
	flavor_profile?: string;
	substitutes?: string;
	description?: string;
	source: string;
	is_custom: boolean;
	created_at: string;
	updated_at: string;
}

export interface FermentableCreate {
	name: string;
	type?: string;
	origin?: string;
	maltster?: string;
	color_srm?: number;
	potential_sg?: number;
	max_in_batch_percent?: number;
	diastatic_power?: number;
	flavor_profile?: string;
	substitutes?: string;
	description?: string;
}

export interface FermentableFilters {
	type?: string;
	origin?: string;
	maltster?: string;
	search?: string;
	is_custom?: boolean;
	limit?: number;
	offset?: number;
}

// Tasting Notes
export interface TastingNoteResponse {
	id: number;
	batch_id: number;
	tasted_at: string;
	appearance_score?: number;
	appearance_notes?: string;
	aroma_score?: number;
	aroma_notes?: string;
	flavor_score?: number;
	flavor_notes?: string;
	mouthfeel_score?: number;
	mouthfeel_notes?: string;
	overall_score?: number;
	overall_notes?: string;
	// BJCP v2 scoring
	scoring_version?: number;
	aroma_malt?: number;
	aroma_hops?: number;
	aroma_fermentation?: number;
	aroma_other?: number;
	appearance_color?: number;
	appearance_clarity?: number;
	appearance_head?: number;
	flavor_malt?: number;
	flavor_hops?: number;
	flavor_bitterness?: number;
	flavor_fermentation?: number;
	flavor_balance?: number;
	flavor_finish?: number;
	mouthfeel_body?: number;
	mouthfeel_carbonation?: number;
	mouthfeel_warmth?: number;
	// Context & style conformance
	serving_temp_c?: number;
	glassware?: string;
	to_style?: boolean;
	style_deviation_notes?: string;
	created_at: string;
	updated_at: string;
}

export interface TastingNoteCreate {
	batch_id?: number; // Will be set from path
	tasted_at?: string;
	appearance_score?: number;
	appearance_notes?: string;
	aroma_score?: number;
	aroma_notes?: string;
	flavor_score?: number;
	flavor_notes?: string;
	mouthfeel_score?: number;
	mouthfeel_notes?: string;
	overall_score?: number;
	overall_notes?: string;
	// BJCP v2 scoring
	scoring_version?: number;
	aroma_malt?: number;
	aroma_hops?: number;
	aroma_fermentation?: number;
	aroma_other?: number;
	appearance_color?: number;
	appearance_clarity?: number;
	appearance_head?: number;
	flavor_malt?: number;
	flavor_hops?: number;
	flavor_bitterness?: number;
	flavor_fermentation?: number;
	flavor_balance?: number;
	flavor_finish?: number;
	mouthfeel_body?: number;
	mouthfeel_carbonation?: number;
	mouthfeel_warmth?: number;
	// Context & style conformance
	serving_temp_c?: number;
	glassware?: string;
	to_style?: boolean;
	style_deviation_notes?: string;
}

export interface TastingNoteUpdate {
	tasted_at?: string;
	appearance_score?: number;
	appearance_notes?: string;
	aroma_score?: number;
	aroma_notes?: string;
	flavor_score?: number;
	flavor_notes?: string;
	mouthfeel_score?: number;
	mouthfeel_notes?: string;
	overall_score?: number;
	overall_notes?: string;
	// BJCP v2 scoring
	scoring_version?: number;
	aroma_malt?: number;
	aroma_hops?: number;
	aroma_fermentation?: number;
	aroma_other?: number;
	appearance_color?: number;
	appearance_clarity?: number;
	appearance_head?: number;
	flavor_malt?: number;
	flavor_hops?: number;
	flavor_bitterness?: number;
	flavor_fermentation?: number;
	flavor_balance?: number;
	flavor_finish?: number;
	mouthfeel_body?: number;
	mouthfeel_carbonation?: number;
	mouthfeel_warmth?: number;
	// Context & style conformance
	serving_temp_c?: number;
	glassware?: string;
	to_style?: boolean;
	style_deviation_notes?: string;
}

export interface BatchResponse {
	id: number;
	recipe_id?: number;
	device_id?: string;
	yeast_strain_id?: number;
	batch_number?: number;
	name?: string;
	status: BatchStatus;
	brew_date?: string;
	start_time?: string;
	end_time?: string;
	// Phase timestamps
	brewing_started_at?: string;
	fermenting_started_at?: string;
	conditioning_started_at?: string;
	completed_at?: string;
	// Measured values
	measured_og?: number;
	measured_fg?: number;
	measured_abv?: number;
	measured_attenuation?: number;
	// Expected stats snapshot, set only once the batch is fermenting or later.
	// Read through batchExpected() in $lib/recipeStats.
	expected_og?: number | null;
	expected_fg?: number | null;
	expected_abv?: number | null;
	expected_ibu?: number | null;
	expected_srm?: number | null;
	// Brew day observations
	actual_mash_temp?: number;
	actual_mash_ph?: number;
	strike_water_volume?: number;
	pre_boil_gravity?: number;
	pre_boil_volume?: number;
	post_boil_volume?: number;
	actual_efficiency?: number;
	brew_day_notes?: string;
	// Packaging info
	packaged_at?: string;
	packaging_type?: string;
	packaging_volume?: number;
	carbonation_method?: string;
	priming_sugar_type?: string;
	priming_sugar_amount?: number;
	packaging_notes?: string;
	notes?: string;
	created_at: string;
	recipe?: RecipeResponse;
	yeast_strain?: YeastStrainResponse;
	tasting_notes?: TastingNoteResponse[];
	// Temperature control
	heater_entity_id?: string;
	cooler_entity_id?: string;
	temp_target?: number;
	temp_hysteresis?: number;
	// Automatic diacetyl rest rule (temperatures in Celsius)
	rest_trigger_percent?: number | null;
	rest_temp_target?: number | null;
	rest_hold_hours?: number | null;
	rest_fired_at?: string | null;
	dry_hop_trigger_sg?: number | null;
	dry_hop_done_at?: string | null;
	// Soft delete
	deleted_at?: string;
	// Reading control
	readings_paused: boolean;
	// Timer state
	timer_phase?: string;
	timer_started_at?: string;
	timer_duration_seconds?: number;
	timer_paused_at?: string;
}

export interface BatchCreate {
	recipe_id?: number;
	device_id?: string;
	yeast_strain_id?: number;
	name?: string;
	status?: BatchStatus;
	brew_date?: string;
	measured_og?: number;
	notes?: string;
	// Temperature control
	heater_entity_id?: string;
	cooler_entity_id?: string;
	temp_target?: number;
	temp_hysteresis?: number;
	// Automatic diacetyl rest rule. rest_trigger_percent: null switches the rule off.
	rest_trigger_percent?: number | null;
	rest_temp_target?: number;
	rest_hold_hours?: number | null;
	dry_hop_trigger_sg?: number | null; // null = default (65% of the way from OG to FG)
}

export interface BatchUpdate {
	name?: string;
	status?: BatchStatus;
	device_id?: string;
	recipe_id?: number;
	yeast_strain_id?: number;
	brew_date?: string;
	start_time?: string;
	end_time?: string;
	measured_og?: number;
	measured_fg?: number;
	// Brew day observations
	actual_mash_temp?: number;
	actual_mash_ph?: number;
	strike_water_volume?: number;
	pre_boil_gravity?: number;
	pre_boil_volume?: number;
	post_boil_volume?: number;
	actual_efficiency?: number;
	brew_day_notes?: string;
	// Packaging info
	packaged_at?: string;
	packaging_type?: string;
	packaging_volume?: number;
	carbonation_method?: string;
	priming_sugar_type?: string;
	priming_sugar_amount?: number;
	packaging_notes?: string;
	notes?: string;
	// Temperature control
	heater_entity_id?: string;
	cooler_entity_id?: string;
	temp_target?: number;
	temp_hysteresis?: number;
	// Automatic diacetyl rest rule. rest_trigger_percent: null switches the rule off.
	rest_trigger_percent?: number | null;
	rest_temp_target?: number;
	rest_hold_hours?: number | null;
	dry_hop_trigger_sg?: number | null; // null = default (65% of the way from OG to FG)
	// Reading control
	readings_paused?: boolean;
	// Timer state
	timer_phase?: string;
	timer_started_at?: string | null;
	timer_duration_seconds?: number;
	timer_paused_at?: string | null;
}

export interface BatchProgressResponse {
	batch_id: number;
	recipe_name?: string;
	status: BatchStatus;
	targets: {
		og?: number;
		fg?: number;
		attenuation?: number;
		abv?: number;
	};
	measured: {
		og?: number;
		current_sg?: number;
		attenuation?: number;
		abv?: number;
	};
	progress: {
		percent_complete?: number;
		sg_remaining?: number;
		estimated_days_remaining?: number;
	};
	temperature: {
		current?: number;
		yeast_min?: number;
		yeast_max?: number;
		status: 'unknown' | 'in_range' | 'too_cold' | 'too_hot';
	};
}

/** Automatic diacetyl rest rule, as the temperature controller sees it. Celsius. */
export interface RestRuleStatus {
	state: 'waiting' | 'holding' | 'started' | 'blocked' | 'inactive';
	trigger_percent: number;
	trigger_sg: number | null;
	rest_temp: number;
	will_raise: boolean;
	hold_hours: number;
	below_since: string | null;
	fired_at: string | null;
}

export interface BatchControlStatus {
	batch_id: number;
	enabled: boolean;
	heater_state?: string;
	heater_entity?: string;
	cooler_state?: string;
	cooler_entity?: string;
	override_active: boolean;
	override_state?: string;
	override_until?: string;
	target_temp?: number;
	hysteresis?: number;
	wort_temp?: number;
	rest?: RestRuleStatus | null;
}

/**
 * Heater entity from Home Assistant
 */
export interface HeaterEntity {
	entity_id: string;
	friendly_name: string;
	state: string | null;
}

/**
 * Override request for heater or cooler control
 */
export interface OverrideRequest {
	device_type?: string; // "heater" or "cooler" (defaults to "heater")
	state: string | null;
	duration_minutes?: number;
	batch_id?: number;
}

/**
 * Fetch available heater entities from Home Assistant
 */
export async function fetchHeaterEntities(): Promise<HeaterEntity[]> {
	const response = await authFetch(`${BASE_URL}/control/heater-entities`);
	if (!response.ok) {
		throw new Error(`Failed to fetch heater entities: ${response.statusText}`);
	}
	return response.json();
}

/**
 * Fetch available cooler entities from Home Assistant
 */
export async function fetchCoolerEntities(): Promise<HeaterEntity[]> {
	const response = await authFetch(`${BASE_URL}/control/cooler-entities`);
	if (!response.ok) {
		throw new Error(`Failed to fetch cooler entities: ${response.statusText}`);
	}
	return response.json();
}

/**
 * Fetch batch control status
 */
export async function fetchBatchControlStatus(batchId: number): Promise<BatchControlStatus> {
	const response = await authFetch(`${BASE_URL}/control/batch/${batchId}/status`);
	if (!response.ok) {
		throw new Error(`Failed to fetch batch control status: ${response.statusText}`);
	}
	return response.json();
}

/**
 * Toggle heater for a specific batch
 */
export async function toggleBatchHeater(batchId: number, state: 'on' | 'off'): Promise<{ success: boolean; message: string; new_state?: string }> {
	const response = await authFetch(`${BASE_URL}/control/heater`, {
		method: 'POST',
		headers: { 'Content-Type': 'application/json' },
		body: JSON.stringify({ state, batch_id: batchId })
	});
	return response.json();
}

/**
 * Set heater override for a batch
 */
export async function setBatchHeaterOverride(
	batchId: number,
	state: 'on' | 'off' | null,
	durationMinutes: number = 60,
	deviceType: string = 'heater'
): Promise<{ success: boolean; message: string; override_state?: string; override_until?: string }> {
	const response = await authFetch(`${BASE_URL}/control/override`, {
		method: 'POST',
		headers: { 'Content-Type': 'application/json' },
		body: JSON.stringify({
			state,
			duration_minutes: durationMinutes,
			batch_id: batchId,
			device_type: deviceType
		})
	});
	if (!response.ok) {
		throw new Error(`HTTP ${response.status} ${response.statusText}`.trim());
	}
	return response.json();
}

/**
 * Fetch batches with optional filtering
 */
export async function fetchBatches(
	status?: BatchStatus,
	deviceId?: string,
	limit: number = 50,
	offset: number = 0,
	deletedOnly: boolean = false
): Promise<BatchResponse[]> {
	const params = new URLSearchParams();
	if (status) params.append('status', status);
	if (deviceId) params.append('device_id', deviceId);
	if (deletedOnly) params.append('deleted_only', 'true');
	params.append('limit', String(limit));
	params.append('offset', String(offset));

	const response = await authFetch(`${BASE_URL}/batches?${params}`);
	if (!response.ok) {
		throw new Error(`Failed to fetch batches: ${response.statusText}`);
	}
	return response.json();
}

/**
 * Fetch active batches (planning or fermenting)
 */
export async function fetchActiveBatches(limit: number = 50, offset: number = 0): Promise<BatchResponse[]> {
	const params = new URLSearchParams();
	params.append('limit', String(limit));
	params.append('offset', String(offset));

	const response = await authFetch(`${BASE_URL}/batches/active?${params}`);
	if (!response.ok) {
		throw new Error(`Failed to fetch active batches: ${response.statusText}`);
	}
	return response.json();
}

/**
 * Fetch completed batches (completed or conditioning)
 */
export async function fetchCompletedBatches(limit: number = 50, offset: number = 0): Promise<BatchResponse[]> {
	const params = new URLSearchParams();
	params.append('limit', String(limit));
	params.append('offset', String(offset));

	const response = await authFetch(`${BASE_URL}/batches/completed?${params}`);
	if (!response.ok) {
		throw new Error(`Failed to fetch completed batches: ${response.statusText}`);
	}
	return response.json();
}

/**
 * Fetch deleted batches
 */
export async function fetchDeletedBatches(limit: number = 50, offset: number = 0): Promise<BatchResponse[]> {
	return fetchBatches(undefined, undefined, limit, offset, true);
}

/**
 * Fetch a single batch by ID
 */
export async function fetchBatch(batchId: number): Promise<BatchResponse> {
	const response = await authFetch(`${BASE_URL}/batches/${batchId}`);
	if (!response.ok) {
		throw new Error(`Failed to fetch batch: ${response.statusText}`);
	}
	return response.json();
}

/**
 * Error text for a failed batch request: prefer the backend's `detail`
 * (e.g. the 409 naming the batch that already uses a heater/cooler/Tilt).
 */
async function batchErrorMessage(response: Response, fallback: string): Promise<string> {
	const body = await response.json().catch(() => null);
	const detail = Array.isArray(body?.detail) ? body.detail.join('; ') : body?.detail;
	return typeof detail === 'string' && detail ? detail : `${fallback}: ${response.statusText}`;
}

/**
 * Create a new batch
 */
export async function createBatch(batch: BatchCreate): Promise<BatchResponse> {
	const response = await authFetch(`${BASE_URL}/batches`, {
		method: 'POST',
		headers: { 'Content-Type': 'application/json' },
		body: JSON.stringify(batch)
	});
	if (!response.ok) {
		throw new Error(await batchErrorMessage(response, 'Failed to create batch'));
	}
	return response.json();
}

/**
 * Update an existing batch
 */
export async function updateBatch(batchId: number, update: BatchUpdate): Promise<BatchResponse> {
	const response = await authFetch(`${BASE_URL}/batches/${batchId}`, {
		method: 'PUT',
		headers: { 'Content-Type': 'application/json' },
		body: JSON.stringify(update)
	});
	if (!response.ok) {
		throw new Error(await batchErrorMessage(response, 'Failed to update batch'));
	}
	return response.json();
}

/**
 * Delete a batch (soft delete by default, hard delete optional)
 */
export async function deleteBatch(batchId: number, hardDelete: boolean = false): Promise<void> {
	const url = `${BASE_URL}/batches/${batchId}/delete`;
	const urlWithParams = hardDelete ? `${url}?hard_delete=true` : url;
	const response = await authFetch(urlWithParams, {
		method: 'POST'
	});
	if (!response.ok) {
		throw new Error(`Failed to delete batch: ${response.statusText}`);
	}
}

/**
 * Restore a soft-deleted batch
 */
export async function restoreBatch(batchId: number): Promise<BatchResponse> {
	const response = await authFetch(`${BASE_URL}/batches/${batchId}/restore`, {
		method: 'POST'
	});
	if (!response.ok) {
		throw new Error(`Failed to restore batch: ${response.statusText}`);
	}
	return response.json();
}

// ============================================================================
// Tasting Notes API
// ============================================================================

/**
 * Fetch all tasting notes for a batch
 */
export async function fetchTastingNotes(batchId: number): Promise<TastingNoteResponse[]> {
	const response = await authFetch(`${BASE_URL}/batches/${batchId}/tasting-notes`);
	if (!response.ok) {
		throw new Error(`Failed to fetch tasting notes: ${response.statusText}`);
	}
	return response.json();
}

/**
 * Create a new tasting note for a batch
 */
export async function createTastingNote(batchId: number, note: TastingNoteCreate): Promise<TastingNoteResponse> {
	const response = await authFetch(`${BASE_URL}/batches/${batchId}/tasting-notes`, {
		method: 'POST',
		headers: { 'Content-Type': 'application/json' },
		body: JSON.stringify(note)
	});
	if (!response.ok) {
		throw new Error(`Failed to create tasting note: ${response.statusText}`);
	}
	return response.json();
}

/**
 * Update a tasting note
 */
export async function updateTastingNote(batchId: number, noteId: number, update: TastingNoteUpdate): Promise<TastingNoteResponse> {
	const response = await authFetch(`${BASE_URL}/batches/${batchId}/tasting-notes/${noteId}`, {
		method: 'PUT',
		headers: { 'Content-Type': 'application/json' },
		body: JSON.stringify(update)
	});
	if (!response.ok) {
		throw new Error(`Failed to update tasting note: ${response.statusText}`);
	}
	return response.json();
}

/**
 * Delete a tasting note
 */
export async function deleteTastingNote(batchId: number, noteId: number): Promise<void> {
	const response = await authFetch(`${BASE_URL}/batches/${batchId}/tasting-notes/${noteId}`, {
		method: 'DELETE'
	});
	if (!response.ok) {
		throw new Error(`Failed to delete tasting note: ${response.statusText}`);
	}
}

/**
 * Fetch fermentation progress for a batch
 */
export async function fetchBatchProgress(batchId: number): Promise<BatchProgressResponse> {
	const response = await authFetch(`${BASE_URL}/batches/${batchId}/progress`);
	if (!response.ok) {
		throw new Error(`Failed to fetch batch progress: ${response.statusText}`);
	}
	return response.json();
}

// ============================================================================
// Recipe Types & API
// ============================================================================

export async function fetchRecipes(limit = 50, offset = 0): Promise<RecipeResponse[]> {
	const response = await authFetch(`${BASE_URL}/recipes?limit=${limit}&offset=${offset}`);
	if (!response.ok) {
		const error = await response.json().catch(() => ({ detail: response.statusText }));
		throw new Error(error.detail || 'Failed to fetch recipes');
	}
	return response.json();
}

export async function fetchRecipe(id: number): Promise<RecipeResponse> {
	const response = await authFetch(`${BASE_URL}/recipes/${id}`);
	if (!response.ok) {
		const error = await response.json().catch(() => ({ detail: response.statusText }));
		throw new Error(error.detail || 'Failed to fetch recipe');
	}
	return response.json();
}

export interface RecipeCreate {
	name: string;
	author?: string;
	style_id?: string | null;
	style?: string | null;
	type?: string;
	batch_size_liters?: number;
	boil_time_minutes?: number;
	efficiency_percent?: number;
	carbonation_vols?: number;
	yeast_name?: string;
	yeast_lab?: string;
	yeast_product_id?: string;
	yeast_temp_min?: number;
	yeast_temp_max?: number;
	yeast_attenuation?: number;
	notes?: string;
	format_extensions?: Record<string, any>;
}

export interface RecipeUpdateData {
	name?: string;
	author?: string;
	style_id?: string | null;
	style?: string | null;
	type?: string;
	batch_size_liters?: number;
	boil_time_minutes?: number;
	efficiency_percent?: number;
	carbonation_vols?: number;
	yeast_name?: string;
	yeast_lab?: string;
	yeast_product_id?: string;
	yeast_temp_min?: number;
	yeast_temp_max?: number;
	yeast_attenuation?: number;
	notes?: string;
	format_extensions?: Record<string, any>;
}

// Unsaved ingredients for POST /recipes/calculate (field names as in
// backend RecipeDraftCalculateRequest).
export interface RecipeDraft {
	batch_size_liters?: number;
	efficiency_percent?: number;
	yeast_attenuation?: number;
	fermentables: {
		name: string;
		amount_kg: number;
		yield_percent?: number;
		potential_sg?: number;
		color_srm?: number;
		type?: string;
	}[];
	hops: {
		name: string;
		amount_grams: number;
		alpha_acid_percent?: number;
		form?: string;
		is_extract?: boolean;
		timing: {
			use: string;
			duration?: { value: number; unit: string };
			temperature?: { value: number; unit: string };
		};
	}[];
	cultures: { attenuation_min_percent?: number; attenuation_max_percent?: number }[];
}

/** Server-side stats for an unsaved recipe. Null when it has no fermentables. */
export async function calculateRecipeDraft(
	draft: RecipeDraft,
	signal?: AbortSignal
): Promise<CalculatedStats | null> {
	const response = await authFetch(`${BASE_URL}/recipes/calculate`, {
		method: 'POST',
		headers: { 'Content-Type': 'application/json' },
		body: JSON.stringify(draft),
		signal
	});
	if (!response.ok) {
		const error = await response.json().catch(() => ({ detail: response.statusText }));
		const detail = Array.isArray(error.detail) ? error.detail.map((d: { msg?: string }) => d.msg ?? d).join('; ') : error.detail;
		throw new Error(detail || 'Failed to calculate recipe');
	}
	return response.json();
}

export async function createRecipe(recipe: RecipeCreate): Promise<RecipeResponse> {
	const response = await authFetch(`${BASE_URL}/recipes`, {
		method: 'POST',
		headers: { 'Content-Type': 'application/json' },
		body: JSON.stringify(recipe)
	});

	if (!response.ok) {
		const error = await response.json().catch(() => ({ detail: response.statusText }));
		// Handle both string and array error formats from backend
		const detail = Array.isArray(error.detail) ? error.detail.join('; ') : error.detail;
		throw new Error(detail || 'Failed to create recipe');
	}

	return response.json();
}

export async function updateRecipe(
	id: number,
	recipe: RecipeUpdateData
): Promise<RecipeResponse> {
	const response = await authFetch(`${BASE_URL}/recipes/${id}`, {
		method: 'PUT',
		headers: { 'Content-Type': 'application/json' },
		body: JSON.stringify(recipe)
	});

	if (!response.ok) {
		const error = await response.json().catch(() => ({ detail: response.statusText }));
		// Handle both string and array error formats from backend
		const detail = Array.isArray(error.detail) ? error.detail.join('; ') : error.detail;
		throw new Error(detail || 'Failed to update recipe');
	}

	return response.json();
}

export async function scaleRecipe(
	id: number,
	targetBatchSizeLiters: number,
	options: { dryRun?: boolean } = {}
): Promise<RecipeResponse> {
	const response = await authFetch(`${BASE_URL}/recipes/${id}/scale`, {
		method: 'POST',
		headers: { 'Content-Type': 'application/json' },
		body: JSON.stringify({
			target_batch_size_liters: targetBatchSizeLiters,
			dry_run: options.dryRun ?? false
		})
	});

	if (!response.ok) {
		const error = await response.json().catch(() => ({ detail: response.statusText }));
		const detail = Array.isArray(error.detail) ? error.detail.join('; ') : error.detail;
		throw new Error(detail || 'Failed to scale recipe');
	}

	return response.json();
}

/**
 * Import recipe from BeerXML, BeerJSON, or Brewfather JSON.
 * Backend auto-detects format from file extension and content.
 *
 * @param file - Recipe file (.xml or .json)
 * @returns Array of imported recipes (typically single recipe)
 * @throws Error with backend validation message if import fails
 */
export async function importRecipe(file: File): Promise<RecipeResponse[]> {
	const formData = new FormData();
	formData.append('file', file);

	const response = await authFetch(`${BASE_URL}/recipes/import`, {
		method: 'POST',
		body: formData
	});

	if (!response.ok) {
		const error = await response.json().catch(() => ({ detail: response.statusText }));
		// Handle both string and array error formats from backend
		const detail = Array.isArray(error.detail) ? error.detail.join('; ') : error.detail;
		throw new Error(detail || 'Failed to import recipe');
	}

	return response.json();
}

export async function deleteRecipe(id: number): Promise<void> {
	const response = await authFetch(`${BASE_URL}/recipes/${id}`, {
		method: 'DELETE'
	});

	if (!response.ok) {
		const error = await response.json().catch(() => ({ detail: response.statusText }));
		throw new Error(error.detail || 'Failed to delete recipe');
	}
}

// ============================================================================
// Maintenance Types & API
// ============================================================================

export interface OrphanedDataReport {
	orphaned_readings_count: number;
	orphaned_readings: number[]; // Reading IDs
	batches_with_orphans: Record<number, number>; // batch_id -> count
}

export interface CleanupPreview {
	readings_to_delete: number[]; // Reading IDs
	total_count: number;
	batch_breakdown: Record<number, number>; // batch_id -> count
}

/**
 * Fetch orphaned data report (readings linked to deleted batches)
 */
export async function fetchOrphanedData(): Promise<OrphanedDataReport> {
	const response = await authFetch(`${BASE_URL}/maintenance/orphaned-data`);
	if (!response.ok) {
		throw new Error(`Failed to fetch orphaned data: ${response.statusText}`);
	}
	return response.json();
}

/**
 * Preview cleanup of readings for deleted batches
 */
export async function previewCleanup(batchIds: number[]): Promise<CleanupPreview> {
	const response = await authFetch(`${BASE_URL}/maintenance/cleanup-readings`, {
		method: 'POST',
		headers: { 'Content-Type': 'application/json' },
		body: JSON.stringify({ deleted_batch_ids: batchIds, dry_run: true })
	});
	if (!response.ok) {
		const error = await response.json().catch(() => ({ detail: response.statusText }));
		throw new Error(error.detail || 'Failed to preview cleanup');
	}
	return response.json();
}

/**
 * Execute cleanup of readings for deleted batches
 */
export async function executeCleanup(batchIds: number[]): Promise<CleanupPreview> {
	const response = await authFetch(`${BASE_URL}/maintenance/cleanup-readings`, {
		method: 'POST',
		headers: { 'Content-Type': 'application/json' },
		body: JSON.stringify({ deleted_batch_ids: batchIds, dry_run: false })
	});
	if (!response.ok) {
		const error = await response.json().catch(() => ({ detail: response.statusText }));
		throw new Error(error.detail || 'Failed to execute cleanup');
	}
	return response.json();
}

// ============================================================================
// Control Events Types & API
// ============================================================================

export interface ControlEvent {
	id: number;
	timestamp: string;
	device_id?: string;
	batch_id?: number;
	action: string; // 'heat_on', 'heat_off', 'cool_on', 'cool_off'
	wort_temp?: number | null; // Temperature in Celsius
	ambient_temp?: number | null; // Temperature in Celsius
	target_temp?: number | null; // Temperature in Celsius
}

/**
 * Fetch control event history for a batch
 */
export async function fetchBatchControlEvents(
	batchId: number,
	hours: number = 24
): Promise<ControlEvent[]> {
	const response = await authFetch(`${BASE_URL}/batches/${batchId}/control-events?hours=${hours}`);
	if (!response.ok) {
		throw new Error(`Failed to fetch control events: ${response.statusText}`);
	}
	return response.json();
}

// ============================================================================
// Fermentation Alerts Types & API
// ============================================================================

export type AlertSeverity = 'info' | 'warning' | 'critical';
export type AlertType =
	| 'stall'
	| 'temperature_high'
	| 'temperature_low'
	| 'anomaly'
	| 'sensor_stale'
	| 'max_on_exceeded'
	| 'equipment_conflict'
	| 'switch_stuck'
	| 'rest_started'
	| 'rest_blocked'
	| 'sensor_offline'
	| 'battery_low'
	| 'temp_runaway'
	| 'dry_hop_due'
	| 'crash_ready'
	| 'crash_not_ready'
	| 'crash_wait_dry_hop';

export interface FermentationAlert {
	id: number;
	batch_id: number;
	device_id?: string;
	alert_type: AlertType;
	severity: AlertSeverity;
	message: string;
	context?: string; // JSON string with additional data
	trigger_reading_id?: number;
	first_detected_at: string;
	last_seen_at: string;
	cleared_at?: string;
}

/**
 * Fetch fermentation alerts for a batch
 */
export async function fetchBatchAlerts(
	batchId: number,
	includeCleared: boolean = false
): Promise<FermentationAlert[]> {
	const params = new URLSearchParams();
	if (includeCleared) params.append('include_cleared', 'true');

	const response = await authFetch(`${BASE_URL}/batches/${batchId}/alerts?${params}`);
	if (!response.ok) {
		throw new Error(`Failed to fetch batch alerts: ${response.statusText}`);
	}
	return response.json();
}

/**
 * Dismiss a single fermentation alert
 */
export async function dismissAlert(
	batchId: number,
	alertId: number
): Promise<{ status: string; alert_id: number; alert_type: string; cleared_at: string }> {
	const response = await authFetch(`${BASE_URL}/batches/${batchId}/alerts/${alertId}/dismiss`, {
		method: 'POST'
	});
	if (!response.ok) {
		const error = await response.json().catch(() => ({ detail: response.statusText }));
		throw new Error(error.detail || 'Failed to dismiss alert');
	}
	return response.json();
}

/**
 * Mark the dry hop as added; clears the dry hop reminder
 */
export async function markDryHopDone(batchId: number): Promise<BatchResponse> {
	const response = await authFetch(`${BASE_URL}/batches/${batchId}/dry-hop-done`, { method: 'POST' });
	if (!response.ok) {
		throw new Error(await batchErrorMessage(response, 'Failed to mark dry hop done'));
	}
	return response.json();
}

/**
 * Not crashing yet (e.g. diacetyl found): take the ready-to-crash notice down.
 * It comes back after gravity holds for another 48 hours (tilt_ui-ifmj).
 */
export async function crashReadyNotYet(batchId: number): Promise<BatchResponse> {
	const response = await authFetch(`${BASE_URL}/batches/${batchId}/crash-ready/not-yet`, { method: 'POST' });
	if (!response.ok) {
		throw new Error(await batchErrorMessage(response, 'Failed to snooze the cold crash notice'));
	}
	return response.json();
}

/**
 * Dismiss all active alerts for a batch
 */
export async function dismissAllAlerts(
	batchId: number
): Promise<{ status: string; count: number; cleared_at?: string }> {
	const response = await authFetch(`${BASE_URL}/batches/${batchId}/alerts/dismiss-all`, {
		method: 'POST'
	});
	if (!response.ok) {
		const error = await response.json().catch(() => ({ detail: response.statusText }));
		throw new Error(error.detail || 'Failed to dismiss alerts');
	}
	return response.json();
}

// ============================================================================
// Yeast Strain API
// ============================================================================

export interface YeastStrainFilters {
	type?: string;
	producer?: string;
	form?: string;
	search?: string;
	is_custom?: boolean;
	limit?: number;
	offset?: number;
}

/**
 * Fetch yeast strains with optional filters
 */
export async function fetchYeastStrains(filters?: YeastStrainFilters): Promise<YeastStrainResponse[]> {
	const params = new URLSearchParams();
	if (filters?.type) params.append('type', filters.type);
	if (filters?.producer) params.append('producer', filters.producer);
	if (filters?.form) params.append('form', filters.form);
	if (filters?.search) params.append('search', filters.search);
	if (filters?.is_custom !== undefined) params.append('is_custom', String(filters.is_custom));
	if (filters?.limit) params.append('limit', String(filters.limit));
	if (filters?.offset) params.append('offset', String(filters.offset));

	const response = await authFetch(`${BASE_URL}/yeast-strains?${params}`);
	if (!response.ok) {
		throw new Error(`Failed to fetch yeast strains: ${response.statusText}`);
	}
	return response.json();
}

/**
 * Fetch a single yeast strain by ID
 */
export async function fetchYeastStrain(id: number): Promise<YeastStrainResponse> {
	const response = await authFetch(`${BASE_URL}/yeast-strains/${id}`);
	if (!response.ok) {
		throw new Error(`Failed to fetch yeast strain: ${response.statusText}`);
	}
	return response.json();
}

/**
 * Fetch yeast strain statistics
 */
export async function fetchYeastStrainStats(): Promise<{ total: number; custom: number; seeded: number }> {
	const response = await authFetch(`${BASE_URL}/yeast-strains/stats`);
	if (!response.ok) {
		throw new Error(`Failed to fetch yeast strain stats: ${response.statusText}`);
	}
	return response.json();
}

/**
 * Fetch list of unique producers
 */
export async function fetchYeastProducers(): Promise<{ producers: string[] }> {
	const response = await authFetch(`${BASE_URL}/yeast-strains/producers`);
	if (!response.ok) {
		throw new Error(`Failed to fetch yeast producers: ${response.statusText}`);
	}
	return response.json();
}

/**
 * Create a custom yeast strain
 */
export async function createYeastStrain(strain: YeastStrainCreate): Promise<YeastStrainResponse> {
	const response = await authFetch(`${BASE_URL}/yeast-strains`, {
		method: 'POST',
		headers: { 'Content-Type': 'application/json' },
		body: JSON.stringify(strain)
	});
	if (!response.ok) {
		throw new Error(`Failed to create yeast strain: ${response.statusText}`);
	}
	return response.json();
}

/**
 * Delete a custom yeast strain
 */
export async function deleteYeastStrain(id: number): Promise<void> {
	const response = await authFetch(`${BASE_URL}/yeast-strains/${id}`, {
		method: 'DELETE'
	});
	if (!response.ok) {
		throw new Error(`Failed to delete yeast strain: ${response.statusText}`);
	}
}

/**
 * Refresh yeast strains from seed file
 */
export async function refreshYeastStrains(): Promise<{
	success: boolean;
	action: string;
	count?: number;
	version?: string;
}> {
	const response = await authFetch(`${BASE_URL}/yeast-strains/refresh`, {
		method: 'POST'
	});
	if (!response.ok) {
		throw new Error(`Failed to refresh yeast strains: ${response.statusText}`);
	}
	return response.json();
}

// ============================================================================
// Hop Variety API
// ============================================================================

/**
 * Fetch hop varieties with optional filters
 */
export async function fetchHopVarieties(filters?: HopVarietyFilters): Promise<HopVarietyResponse[]> {
	const params = new URLSearchParams();
	if (filters?.origin) params.append('origin', filters.origin);
	if (filters?.purpose) params.append('purpose', filters.purpose);
	if (filters?.search) params.append('search', filters.search);
	if (filters?.is_custom !== undefined) params.append('is_custom', String(filters.is_custom));
	if (filters?.limit) params.append('limit', String(filters.limit));
	if (filters?.offset) params.append('offset', String(filters.offset));

	const response = await authFetch(`${BASE_URL}/hop-varieties?${params}`);
	if (!response.ok) {
		throw new Error(`Failed to fetch hop varieties: ${response.statusText}`);
	}
	return response.json();
}

/**
 * Fetch a single hop variety by ID
 */
export async function fetchHopVariety(id: number): Promise<HopVarietyResponse> {
	const response = await authFetch(`${BASE_URL}/hop-varieties/${id}`);
	if (!response.ok) {
		throw new Error(`Failed to fetch hop variety: ${response.statusText}`);
	}
	return response.json();
}

/**
 * Fetch hop variety statistics
 */
export async function fetchHopVarietyStats(): Promise<{ total: number; custom: number; seeded: number }> {
	const response = await authFetch(`${BASE_URL}/hop-varieties/stats`);
	if (!response.ok) {
		throw new Error(`Failed to fetch hop variety stats: ${response.statusText}`);
	}
	return response.json();
}

/**
 * Fetch list of unique hop origins
 */
export async function fetchHopOrigins(): Promise<{ origins: string[] }> {
	const response = await authFetch(`${BASE_URL}/hop-varieties/origins`);
	if (!response.ok) {
		throw new Error(`Failed to fetch hop origins: ${response.statusText}`);
	}
	return response.json();
}

/**
 * Create a custom hop variety
 */
export async function createHopVariety(variety: HopVarietyCreate): Promise<HopVarietyResponse> {
	const response = await authFetch(`${BASE_URL}/hop-varieties`, {
		method: 'POST',
		headers: { 'Content-Type': 'application/json' },
		body: JSON.stringify(variety)
	});
	if (!response.ok) {
		throw new Error(`Failed to create hop variety: ${response.statusText}`);
	}
	return response.json();
}

/**
 * Delete a custom hop variety
 */
export async function deleteHopVariety(id: number): Promise<void> {
	const response = await authFetch(`${BASE_URL}/hop-varieties/${id}`, {
		method: 'DELETE'
	});
	if (!response.ok) {
		throw new Error(`Failed to delete hop variety: ${response.statusText}`);
	}
}

/**
 * Refresh hop varieties from seed file
 */
export async function refreshHopVarieties(): Promise<{
	success: boolean;
	action: string;
	count?: number;
	version?: string;
}> {
	const response = await authFetch(`${BASE_URL}/hop-varieties/refresh`, {
		method: 'POST'
	});
	if (!response.ok) {
		throw new Error(`Failed to refresh hop varieties: ${response.statusText}`);
	}
	return response.json();
}

// ============================================================================
// Fermentables API
// ============================================================================

/**
 * Fetch fermentables with optional filters
 */
export async function fetchFermentables(filters?: FermentableFilters): Promise<FermentableResponse[]> {
	const params = new URLSearchParams();
	if (filters?.type) params.append('type', filters.type);
	if (filters?.origin) params.append('origin', filters.origin);
	if (filters?.maltster) params.append('maltster', filters.maltster);
	if (filters?.search) params.append('search', filters.search);
	if (filters?.is_custom !== undefined) params.append('is_custom', String(filters.is_custom));
	if (filters?.limit) params.append('limit', String(filters.limit));
	if (filters?.offset) params.append('offset', String(filters.offset));

	const response = await authFetch(`${BASE_URL}/fermentables?${params}`);
	if (!response.ok) {
		throw new Error(`Failed to fetch fermentables: ${response.statusText}`);
	}
	return response.json();
}

/**
 * Fetch a single fermentable by ID
 */
export async function fetchFermentable(id: number): Promise<FermentableResponse> {
	const response = await authFetch(`${BASE_URL}/fermentables/${id}`);
	if (!response.ok) {
		throw new Error(`Failed to fetch fermentable: ${response.statusText}`);
	}
	return response.json();
}

/**
 * Fetch fermentable statistics
 */
export async function fetchFermentableStats(): Promise<{ total: number; custom: number; seeded: number }> {
	const response = await authFetch(`${BASE_URL}/fermentables/stats`);
	if (!response.ok) {
		throw new Error(`Failed to fetch fermentable stats: ${response.statusText}`);
	}
	return response.json();
}

/**
 * Fetch list of unique fermentable types
 */
export async function fetchFermentableTypes(): Promise<{ types: string[] }> {
	const response = await authFetch(`${BASE_URL}/fermentables/types`);
	if (!response.ok) {
		throw new Error(`Failed to fetch fermentable types: ${response.statusText}`);
	}
	return response.json();
}

/**
 * Fetch list of unique fermentable origins
 */
export async function fetchFermentableOrigins(): Promise<{ origins: string[] }> {
	const response = await authFetch(`${BASE_URL}/fermentables/origins`);
	if (!response.ok) {
		throw new Error(`Failed to fetch fermentable origins: ${response.statusText}`);
	}
	return response.json();
}

/**
 * Fetch list of unique maltsters
 */
export async function fetchMaltsters(): Promise<{ maltsters: string[] }> {
	const response = await authFetch(`${BASE_URL}/fermentables/maltsters`);
	if (!response.ok) {
		throw new Error(`Failed to fetch maltsters: ${response.statusText}`);
	}
	return response.json();
}

/**
 * Create a custom fermentable
 */
export async function createFermentable(fermentable: FermentableCreate): Promise<FermentableResponse> {
	const response = await authFetch(`${BASE_URL}/fermentables`, {
		method: 'POST',
		headers: { 'Content-Type': 'application/json' },
		body: JSON.stringify(fermentable)
	});
	if (!response.ok) {
		throw new Error(`Failed to create fermentable: ${response.statusText}`);
	}
	return response.json();
}

/**
 * Delete a custom fermentable
 */
export async function deleteFermentable(id: number): Promise<void> {
	const response = await authFetch(`${BASE_URL}/fermentables/${id}`, {
		method: 'DELETE'
	});
	if (!response.ok) {
		throw new Error(`Failed to delete fermentable: ${response.statusText}`);
	}
}

/**
 * Refresh fermentables from seed file
 */
export async function refreshFermentables(): Promise<{
	success: boolean;
	action: string;
	count?: number;
	version?: string;
}> {
	const response = await authFetch(`${BASE_URL}/fermentables/refresh`, {
		method: 'POST'
	});
	if (!response.ok) {
		throw new Error(`Failed to refresh fermentables: ${response.statusText}`);
	}
	return response.json();
}

// ============================================================================
// Inventory Types & API
// ============================================================================

// Equipment Types
export type EquipmentType =
	| 'kettle'
	| 'fermenter'
	| 'pump'
	| 'chiller'
	| 'mill'
	| 'mash_tun'
	| 'lauter_tun'
	| 'hot_liquor_tank'
	| 'bottling'
	| 'kegging'
	| 'all_in_one'
	| 'other';

export interface EquipmentResponse {
	id: number;
	name: string;
	type: EquipmentType;
	brand?: string;
	model?: string;
	capacity_liters?: number;
	capacity_kg?: number;
	is_active: boolean;
	notes?: string;
	created_at: string;
	updated_at: string;
}

export interface EquipmentCreate {
	name: string;
	type: EquipmentType;
	brand?: string;
	model?: string;
	capacity_liters?: number;
	capacity_kg?: number;
	is_active?: boolean;
	notes?: string;
}

export interface EquipmentUpdate {
	name?: string;
	type?: EquipmentType;
	brand?: string;
	model?: string;
	capacity_liters?: number;
	capacity_kg?: number;
	is_active?: boolean;
	notes?: string;
}

// Hop Inventory Types
export type HopForm = 'pellet' | 'leaf' | 'plug';

export interface HopInventoryResponse {
	id: number;
	variety: string;
	amount_grams: number;
	alpha_acid_percent?: number;
	crop_year?: number;
	form: HopForm;
	storage_location?: string;
	purchase_date?: string;
	supplier?: string;
	lot_number?: string;
	notes?: string;
	created_at: string;
	updated_at: string;
}

export interface HopInventoryCreate {
	variety: string;
	amount_grams: number;
	alpha_acid_percent?: number;
	crop_year?: number;
	form?: HopForm;
	storage_location?: string;
	purchase_date?: string;
	supplier?: string;
	lot_number?: string;
	notes?: string;
}

export interface HopInventoryUpdate {
	variety?: string;
	amount_grams?: number;
	alpha_acid_percent?: number;
	crop_year?: number;
	form?: HopForm;
	storage_location?: string;
	purchase_date?: string;
	supplier?: string;
	lot_number?: string;
	notes?: string;
}

export interface HopSummary {
	total_items: number;
	total_grams: number;
	unique_varieties: number;
}

// Yeast Inventory Types
export type YeastInventoryForm = 'dry' | 'liquid' | 'slant' | 'harvested';

export interface YeastInventoryResponse {
	id: number;
	yeast_strain_id?: number;
	custom_name?: string;
	quantity: number;
	form: YeastInventoryForm;
	manufacture_date?: string;
	expiry_date?: string;
	generation?: number;
	source_batch_id?: number;
	storage_location?: string;
	supplier?: string;
	lot_number?: string;
	notes?: string;
	created_at: string;
	updated_at: string;
	yeast_strain?: YeastStrainResponse;
}

export interface YeastInventoryCreate {
	yeast_strain_id?: number;
	custom_name?: string;
	quantity?: number;
	form: YeastInventoryForm;
	manufacture_date?: string;
	expiry_date?: string;
	generation?: number;
	source_batch_id?: number;
	storage_location?: string;
	supplier?: string;
	lot_number?: string;
	notes?: string;
}

export interface YeastInventoryUpdate {
	yeast_strain_id?: number;
	custom_name?: string;
	quantity?: number;
	form?: YeastInventoryForm;
	manufacture_date?: string;
	expiry_date?: string;
	generation?: number;
	source_batch_id?: number;
	storage_location?: string;
	supplier?: string;
	lot_number?: string;
	notes?: string;
}

export interface YeastInventorySummary {
	total_items: number;
	total_quantity: number;
	expiring_soon: number;
	expired: number;
}

// Equipment API
export async function fetchEquipment(params?: {
	type?: EquipmentType;
	is_active?: boolean;
	limit?: number;
	offset?: number;
}): Promise<EquipmentResponse[]> {
	const urlParams = new URLSearchParams();
	if (params?.type) urlParams.append('type', params.type);
	if (params?.is_active !== undefined) urlParams.append('is_active', String(params.is_active));
	if (params?.limit) urlParams.append('limit', String(params.limit));
	if (params?.offset) urlParams.append('offset', String(params.offset));

	const response = await authFetch(`${BASE_URL}/inventory/equipment?${urlParams}`);
	if (!response.ok) {
		throw new Error(`Failed to fetch equipment: ${response.statusText}`);
	}
	return response.json();
}

export async function fetchEquipmentTypes(): Promise<string[]> {
	const response = await authFetch(`${BASE_URL}/inventory/equipment/types`);
	if (!response.ok) {
		throw new Error(`Failed to fetch equipment types: ${response.statusText}`);
	}
	return response.json();
}

export async function fetchEquipmentItem(id: number): Promise<EquipmentResponse> {
	const response = await authFetch(`${BASE_URL}/inventory/equipment/${id}`);
	if (!response.ok) {
		throw new Error(`Failed to fetch equipment: ${response.statusText}`);
	}
	return response.json();
}

export async function createEquipment(equipment: EquipmentCreate): Promise<EquipmentResponse> {
	const response = await authFetch(`${BASE_URL}/inventory/equipment`, {
		method: 'POST',
		headers: { 'Content-Type': 'application/json' },
		body: JSON.stringify(equipment)
	});
	if (!response.ok) {
		const error = await response.json().catch(() => ({ detail: response.statusText }));
		throw new Error(error.detail || 'Failed to create equipment');
	}
	return response.json();
}

export async function updateEquipment(id: number, equipment: EquipmentUpdate): Promise<EquipmentResponse> {
	const response = await authFetch(`${BASE_URL}/inventory/equipment/${id}`, {
		method: 'PUT',
		headers: { 'Content-Type': 'application/json' },
		body: JSON.stringify(equipment)
	});
	if (!response.ok) {
		const error = await response.json().catch(() => ({ detail: response.statusText }));
		throw new Error(error.detail || 'Failed to update equipment');
	}
	return response.json();
}

export async function deleteEquipment(id: number): Promise<void> {
	const response = await authFetch(`${BASE_URL}/inventory/equipment/${id}`, {
		method: 'DELETE'
	});
	if (!response.ok) {
		throw new Error(`Failed to delete equipment: ${response.statusText}`);
	}
}

// Hop Inventory API
export async function fetchHopInventory(params?: {
	variety?: string;
	form?: HopForm;
	min_amount_grams?: number;
	limit?: number;
	offset?: number;
}): Promise<HopInventoryResponse[]> {
	const urlParams = new URLSearchParams();
	if (params?.variety) urlParams.append('variety', params.variety);
	if (params?.form) urlParams.append('form', params.form);
	if (params?.min_amount_grams !== undefined) urlParams.append('min_amount_grams', String(params.min_amount_grams));
	if (params?.limit) urlParams.append('limit', String(params.limit));
	if (params?.offset) urlParams.append('offset', String(params.offset));

	const response = await authFetch(`${BASE_URL}/inventory/hops?${urlParams}`);
	if (!response.ok) {
		throw new Error(`Failed to fetch hop inventory: ${response.statusText}`);
	}
	return response.json();
}

export async function fetchHopSummary(): Promise<HopSummary> {
	const response = await authFetch(`${BASE_URL}/inventory/hops/summary`);
	if (!response.ok) {
		throw new Error(`Failed to fetch hop summary: ${response.statusText}`);
	}
	return response.json();
}

export async function fetchHopItem(id: number): Promise<HopInventoryResponse> {
	const response = await authFetch(`${BASE_URL}/inventory/hops/${id}`);
	if (!response.ok) {
		throw new Error(`Failed to fetch hop: ${response.statusText}`);
	}
	return response.json();
}

export async function createHopInventory(hop: HopInventoryCreate): Promise<HopInventoryResponse> {
	const response = await authFetch(`${BASE_URL}/inventory/hops`, {
		method: 'POST',
		headers: { 'Content-Type': 'application/json' },
		body: JSON.stringify(hop)
	});
	if (!response.ok) {
		const error = await response.json().catch(() => ({ detail: response.statusText }));
		throw new Error(error.detail || 'Failed to create hop inventory');
	}
	return response.json();
}

export async function updateHopInventory(id: number, hop: HopInventoryUpdate): Promise<HopInventoryResponse> {
	const response = await authFetch(`${BASE_URL}/inventory/hops/${id}`, {
		method: 'PUT',
		headers: { 'Content-Type': 'application/json' },
		body: JSON.stringify(hop)
	});
	if (!response.ok) {
		const error = await response.json().catch(() => ({ detail: response.statusText }));
		throw new Error(error.detail || 'Failed to update hop inventory');
	}
	return response.json();
}

export async function adjustHopAmount(id: number, delta_grams: number): Promise<HopInventoryResponse> {
	const response = await authFetch(`${BASE_URL}/inventory/hops/${id}/adjust`, {
		method: 'PATCH',
		headers: { 'Content-Type': 'application/json' },
		body: JSON.stringify({ delta_grams })
	});
	if (!response.ok) {
		const error = await response.json().catch(() => ({ detail: response.statusText }));
		throw new Error(error.detail || 'Failed to adjust hop amount');
	}
	return response.json();
}

export async function deleteHopInventory(id: number): Promise<void> {
	const response = await authFetch(`${BASE_URL}/inventory/hops/${id}`, {
		method: 'DELETE'
	});
	if (!response.ok) {
		throw new Error(`Failed to delete hop: ${response.statusText}`);
	}
}

// Yeast Inventory API
export async function fetchYeastInventory(params?: {
	query?: string;
	form?: YeastInventoryForm;
	include_expired?: boolean;
	limit?: number;
	offset?: number;
}): Promise<YeastInventoryResponse[]> {
	const urlParams = new URLSearchParams();
	if (params?.query) urlParams.append('query', params.query);
	if (params?.form) urlParams.append('form', params.form);
	if (params?.include_expired !== undefined) urlParams.append('include_expired', String(params.include_expired));
	if (params?.limit) urlParams.append('limit', String(params.limit));
	if (params?.offset) urlParams.append('offset', String(params.offset));

	const response = await authFetch(`${BASE_URL}/inventory/yeast?${urlParams}`);
	if (!response.ok) {
		throw new Error(`Failed to fetch yeast inventory: ${response.statusText}`);
	}
	return response.json();
}

export async function fetchExpiringYeast(days: number = 30): Promise<YeastInventoryResponse[]> {
	const response = await authFetch(`${BASE_URL}/inventory/yeast/expiring-soon?days=${days}`);
	if (!response.ok) {
		throw new Error(`Failed to fetch expiring yeast: ${response.statusText}`);
	}
	return response.json();
}

export async function fetchYeastInventorySummary(): Promise<YeastInventorySummary> {
	const response = await authFetch(`${BASE_URL}/inventory/yeast/summary`);
	if (!response.ok) {
		throw new Error(`Failed to fetch yeast summary: ${response.statusText}`);
	}
	return response.json();
}

export async function fetchYeastInventoryItem(id: number): Promise<YeastInventoryResponse> {
	const response = await authFetch(`${BASE_URL}/inventory/yeast/${id}`);
	if (!response.ok) {
		throw new Error(`Failed to fetch yeast: ${response.statusText}`);
	}
	return response.json();
}

export async function createYeastInventory(yeast: YeastInventoryCreate): Promise<YeastInventoryResponse> {
	const response = await authFetch(`${BASE_URL}/inventory/yeast`, {
		method: 'POST',
		headers: { 'Content-Type': 'application/json' },
		body: JSON.stringify(yeast)
	});
	if (!response.ok) {
		const error = await response.json().catch(() => ({ detail: response.statusText }));
		throw new Error(error.detail || 'Failed to create yeast inventory');
	}
	return response.json();
}

export async function updateYeastInventory(id: number, yeast: YeastInventoryUpdate): Promise<YeastInventoryResponse> {
	const response = await authFetch(`${BASE_URL}/inventory/yeast/${id}`, {
		method: 'PUT',
		headers: { 'Content-Type': 'application/json' },
		body: JSON.stringify(yeast)
	});
	if (!response.ok) {
		const error = await response.json().catch(() => ({ detail: response.statusText }));
		throw new Error(error.detail || 'Failed to update yeast inventory');
	}
	return response.json();
}

export async function useYeast(id: number, quantity: number = 1): Promise<YeastInventoryResponse> {
	const response = await authFetch(`${BASE_URL}/inventory/yeast/${id}/use`, {
		method: 'PATCH',
		headers: { 'Content-Type': 'application/json' },
		body: JSON.stringify({ quantity })
	});
	if (!response.ok) {
		const error = await response.json().catch(() => ({ detail: response.statusText }));
		throw new Error(error.detail || 'Failed to use yeast');
	}
	return response.json();
}

export async function harvestYeast(source_batch_id: number, quantity: number = 1, notes?: string): Promise<YeastInventoryResponse> {
	const response = await authFetch(`${BASE_URL}/inventory/yeast/harvest`, {
		method: 'POST',
		headers: { 'Content-Type': 'application/json' },
		body: JSON.stringify({ source_batch_id, quantity, notes })
	});
	if (!response.ok) {
		const error = await response.json().catch(() => ({ detail: response.statusText }));
		throw new Error(error.detail || 'Failed to harvest yeast');
	}
	return response.json();
}

export async function deleteYeastInventory(id: number): Promise<void> {
	const response = await authFetch(`${BASE_URL}/inventory/yeast/${id}`, {
		method: 'DELETE'
	});
	if (!response.ok) {
		throw new Error(`Failed to delete yeast: ${response.statusText}`);
	}
}

// ============================================================================
// AI Recipe Review
// ============================================================================

export interface RecipeReviewFermentable {
	name: string;
	amount_kg: number;
	color_srm?: number;
	type?: string;
}

export interface RecipeReviewHop {
	name: string;
	amount_grams: number;
	boil_time_minutes: number;
	alpha_acid_percent?: number;
	use?: string;
	// Abstrax-style extract semantics (tilt_ui-0l5).
	is_extract?: boolean;
	amount_ml?: number | null;
}

export interface RecipeReviewYeast {
	name: string;
	producer?: string;
	attenuation?: number;
}

export interface RecipeReviewRequest {
	name: string;
	style: string;
	og: number;
	fg: number;
	abv: number;
	ibu: number;
	color_srm: number;
	fermentables: RecipeReviewFermentable[];
	hops: RecipeReviewHop[];
	yeast?: RecipeReviewYeast;
}

export interface RecipeReviewResponse {
	review: string;
	style_found: boolean;
	style_name?: string;
	model: string;
}

export async function reviewRecipe(request: RecipeReviewRequest): Promise<RecipeReviewResponse> {
	const response = await authFetch(`${BASE_URL}/assistant/review-recipe`, {
		method: 'POST',
		headers: { 'Content-Type': 'application/json' },
		body: JSON.stringify(request)
	});
	if (!response.ok) {
		const error = await response.json().catch(() => ({ detail: response.statusText }));
		throw new Error(error.detail || 'Failed to review recipe');
	}
	return response.json();
}

// Saved reviews of a stored recipe (tilt_ui-de6v)
export interface StatCheck {
	value: number | null;
	min: number | null;
	max: number | null;
	unit: string;
	status: string;
}

export interface SavedReviewSummary {
	id: number;
	created_at: string | null;
	score: number | null; // the AI judge's Style Fit Score
	stats_score: number | null; // stats inside the style range, computed (0-10)
	style_name: string | null;
	model: string | null;
	fingerprint: string;
}

export interface SavedReview extends SavedReviewSummary {
	review: string;
	compliance: Record<string, StatCheck> | null;
}

async function reviewJson<T>(response: Response, what: string): Promise<T> {
	if (!response.ok) {
		const error = await response.json().catch(() => ({ detail: response.statusText }));
		throw new Error(error.detail || `Failed to ${what}`);
	}
	return response.json();
}

export async function fetchRecipeReviews(
	recipeId: number
): Promise<{ current_fingerprint: string; reviews: SavedReviewSummary[] }> {
	return reviewJson(await authFetch(`${BASE_URL}/recipes/${recipeId}/reviews`), 'load reviews');
}

export async function fetchRecipeReview(recipeId: number, reviewId: number): Promise<SavedReview> {
	return reviewJson(await authFetch(`${BASE_URL}/recipes/${recipeId}/reviews/${reviewId}`), 'load review');
}

export async function runRecipeReview(recipeId: number): Promise<SavedReview> {
	return reviewJson(await authFetch(`${BASE_URL}/recipes/${recipeId}/reviews`, { method: 'POST' }), 'review recipe');
}

// ============================================================================
// BJCP Styles API
// ============================================================================

export interface BJCPStyleResponse {
	id: string;
	guide: string;
	category_number: string;
	style_letter?: string;
	name: string;
	category: string;
	type?: string;
	og_min?: number;
	og_max?: number;
	fg_min?: number;
	fg_max?: number;
	ibu_min?: number;
	ibu_max?: number;
	srm_min?: number;
	srm_max?: number;
	abv_min?: number;
	abv_max?: number;
	description?: string;
}

/**
 * Search BJCP styles by name
 */
export async function searchStyles(query: string, limit: number = 10): Promise<BJCPStyleResponse[]> {
	const params = new URLSearchParams();
	params.append('q', query);
	params.append('limit', String(limit));

	const response = await authFetch(`${BASE_URL}/recipes/styles/search?${params}`);
	if (!response.ok) {
		throw new Error(`Failed to search styles: ${response.statusText}`);
	}
	return response.json();
}

/**
 * Get a specific BJCP style by ID
 */
export async function getStyle(styleId: string): Promise<BJCPStyleResponse> {
	const response = await authFetch(`${BASE_URL}/recipes/styles/${encodeURIComponent(styleId)}`);
	if (!response.ok) {
		throw new Error(`Failed to get style: ${response.statusText}`);
	}
	return response.json();
}

/**
 * List all BJCP styles with optional filters
 */
export async function listStyles(params?: {
	category?: string;
	type?: string;
	limit?: number;
}): Promise<BJCPStyleResponse[]> {
	const urlParams = new URLSearchParams();
	if (params?.category) urlParams.append('category', params.category);
	if (params?.type) urlParams.append('type', params.type);
	if (params?.limit) urlParams.append('limit', String(params.limit));

	const response = await authFetch(`${BASE_URL}/recipes/styles?${urlParams}`);
	if (!response.ok) {
		throw new Error(`Failed to list styles: ${response.statusText}`);
	}
	return response.json();
}

// ============================================================================
// Batch Reflections API
// ============================================================================

export type ReflectionPhase = 'brew_day' | 'fermentation' | 'packaging' | 'conditioning';

export interface BatchReflectionResponse {
	id: number;
	batch_id: number;
	user_id?: string;
	phase: ReflectionPhase;
	created_at: string;
	updated_at: string;
	metrics?: Record<string, number>;
	what_went_well?: string;
	what_went_wrong?: string;
	lessons_learned?: string;
	next_time_changes?: string;
	ai_summary?: string;
	ai_generated_at?: string;
	ai_model_version?: string;
}

export interface BatchReflectionCreate {
	phase: ReflectionPhase;
	metrics?: Record<string, number>;
	what_went_well?: string;
	what_went_wrong?: string;
	lessons_learned?: string;
	next_time_changes?: string;
}

export interface BatchReflectionUpdate {
	metrics?: Record<string, number>;
	what_went_well?: string;
	what_went_wrong?: string;
	lessons_learned?: string;
	next_time_changes?: string;
}

export interface BrewingLearningResponse {
	id: number;
	category: 'equipment' | 'technique' | 'recipe' | 'ingredient' | 'correction';
	learning: string;
	source_context?: string;
	created_at: string;
	updated_at: string;
}

export interface BrewingLearningUpdate {
	learning?: string;
	category?: 'equipment' | 'technique' | 'recipe' | 'ingredient' | 'correction';
	source_context?: string;
}

/**
 * Fetch all reflections for a batch
 */
export async function fetchBatchReflections(batchId: number): Promise<BatchReflectionResponse[]> {
	const response = await authFetch(`${BASE_URL}/batches/${batchId}/reflections`);
	if (!response.ok) {
		throw new Error(`Failed to fetch reflections: ${response.statusText}`);
	}
	return response.json();
}

/**
 * Fetch a specific reflection by phase
 */
export async function fetchBatchReflectionByPhase(batchId: number, phase: ReflectionPhase): Promise<BatchReflectionResponse | null> {
	const response = await authFetch(`${BASE_URL}/batches/${batchId}/reflections/${phase}`);
	if (response.status === 404) {
		return null;
	}
	if (!response.ok) {
		throw new Error(`Failed to fetch reflection: ${response.statusText}`);
	}
	return response.json();
}

/**
 * Create a new reflection for a batch
 */
export async function createBatchReflection(batchId: number, reflection: BatchReflectionCreate): Promise<BatchReflectionResponse> {
	const response = await authFetch(`${BASE_URL}/batches/${batchId}/reflections`, {
		method: 'POST',
		headers: { 'Content-Type': 'application/json' },
		body: JSON.stringify(reflection)
	});
	if (!response.ok) {
		throw new Error(`Failed to create reflection: ${response.statusText}`);
	}
	return response.json();
}

/**
 * Update an existing reflection
 */
export async function updateBatchReflection(batchId: number, reflectionId: number, update: BatchReflectionUpdate): Promise<BatchReflectionResponse> {
	const response = await authFetch(`${BASE_URL}/batches/${batchId}/reflections/${reflectionId}`, {
		method: 'PUT',
		headers: { 'Content-Type': 'application/json' },
		body: JSON.stringify(update)
	});
	if (!response.ok) {
		throw new Error(`Failed to update reflection: ${response.statusText}`);
	}
	return response.json();
}

/**
 * Delete a reflection
 */
export async function deleteBatchReflection(batchId: number, reflectionId: number): Promise<void> {
	const response = await authFetch(`${BASE_URL}/batches/${batchId}/reflections/${reflectionId}`, {
		method: 'DELETE'
	});
	if (!response.ok) {
		throw new Error(`Failed to delete reflection: ${response.statusText}`);
	}
}

/**
 * Regenerate AI insights for a reflection
 */
export async function regenerateReflectionInsights(batchId: number, reflectionId: number): Promise<BatchReflectionResponse> {
	const response = await authFetch(`${BASE_URL}/batches/${batchId}/reflections/${reflectionId}/regenerate-insights`, {
		method: 'POST'
	});
	if (!response.ok) {
		throw new Error(`Failed to regenerate insights: ${response.statusText}`);
	}
	return response.json();
}

// ============================================================================
// Brewing Learnings API
// ============================================================================

/**
 * Fetch all brewing learnings, optionally filtered by category
 */
export async function getLearnings(category?: string): Promise<BrewingLearningResponse[]> {
	const params = category ? `?category=${category}` : '';
	const response = await authFetch(`${BASE_URL}/learnings${params}`);
	if (!response.ok) throw new Error(`Failed to fetch learnings: ${response.statusText}`);
	return response.json();
}

/**
 * Update an existing brewing learning
 */
export async function updateLearning(id: number, update: BrewingLearningUpdate): Promise<BrewingLearningResponse> {
	const response = await authFetch(`${BASE_URL}/learnings/${id}`, {
		method: 'PUT',
		headers: { 'Content-Type': 'application/json' },
		body: JSON.stringify(update),
	});
	if (!response.ok) throw new Error(`Failed to update learning: ${response.statusText}`);
	return response.json();
}

/**
 * Delete a brewing learning
 */
export async function deleteLearning(id: number): Promise<void> {
	const response = await authFetch(`${BASE_URL}/learnings/${id}`, { method: 'DELETE' });
	if (!response.ok) throw new Error(`Failed to delete learning: ${response.statusText}`);
}

// ============================================================================
// Assistant memory (Memory page)
// ============================================================================

export interface MemoryItem {
	id: string;
	text: string;
	source: 'learning' | 'chat';
	created_at: string | null;
}

async function memoryError(response: Response): Promise<string> {
	try {
		const body = await response.json();
		if (typeof body?.detail === 'string') return body.detail;
	} catch {
		/* no JSON body */
	}
	return `Failed to delete memory: ${response.statusText}`;
}

export async function getMemory(): Promise<MemoryItem[]> {
	const response = await authFetch(`${BASE_URL}/memory`);
	if (!response.ok) throw new Error(`Failed to load memory: ${response.statusText}`);
	return response.json();
}

export async function deleteMemoryItem(id: string): Promise<void> {
	const response = await authFetch(`${BASE_URL}/memory/${encodeURIComponent(id)}`, { method: 'DELETE' });
	if (!response.ok) throw new Error(await memoryError(response));
}

export async function deleteAllMemory(): Promise<void> {
	const response = await authFetch(`${BASE_URL}/memory`, { method: 'DELETE' });
	if (!response.ok) throw new Error(await memoryError(response));
}

// ============================================================================
// Recipe Nested Collections API
// ============================================================================

// Input types (for PUT requests)
export interface MashStepInput {
	step_number: number;
	name: string;
	type: string;
	temp_c: number;
	time_minutes: number;
	infusion_amount_liters?: number;
	infusion_temp_c?: number;
	ramp_time_minutes?: number;
}

export interface FermentationStepInput {
	step_number: number;
	type: string;
	temp_c: number;
	time_days: number;
}

export interface WaterProfileInput {
	profile_type: string;
	name?: string;
	calcium_ppm?: number;
	magnesium_ppm?: number;
	sodium_ppm?: number;
	chloride_ppm?: number;
	sulfate_ppm?: number;
	bicarbonate_ppm?: number;
	ph?: number;
	alkalinity?: number;
}

export interface WaterAdjustmentInput {
	stage: string;
	volume_liters?: number;
	calcium_sulfate_g?: number;
	calcium_chloride_g?: number;
	magnesium_sulfate_g?: number;
	sodium_bicarbonate_g?: number;
	calcium_carbonate_g?: number;
	calcium_hydroxide_g?: number;
	magnesium_chloride_g?: number;
	sodium_chloride_g?: number;
	acid_type?: string;
	acid_ml?: number;
	acid_concentration_percent?: number;
}

export interface MiscInput {
	name: string;
	type: string;
	use: string;
	time_min?: number;
	amount_kg?: number;
	amount_unit?: string;
	use_for?: string;
	notes?: string;
}

// Mash Steps API
export async function fetchRecipeMashSteps(recipeId: number): Promise<MashStepResponse[]> {
	const response = await authFetch(`${BASE_URL}/recipes/${recipeId}/mash-steps`);
	if (!response.ok) throw new Error('Failed to fetch mash steps');
	return response.json();
}

export async function updateRecipeMashSteps(recipeId: number, steps: MashStepInput[]): Promise<MashStepResponse[]> {
	const response = await authFetch(`${BASE_URL}/recipes/${recipeId}/mash-steps`, {
		method: 'PUT',
		headers: { 'Content-Type': 'application/json' },
		body: JSON.stringify(steps)
	});
	if (!response.ok) throw new Error('Failed to update mash steps');
	return response.json();
}

export async function deleteRecipeMashSteps(recipeId: number): Promise<void> {
	const response = await authFetch(`${BASE_URL}/recipes/${recipeId}/mash-steps`, { method: 'DELETE' });
	if (!response.ok) throw new Error('Failed to delete mash steps');
}

// Fermentation Steps API
export async function fetchRecipeFermentationSteps(recipeId: number): Promise<FermentationStepResponse[]> {
	const response = await authFetch(`${BASE_URL}/recipes/${recipeId}/fermentation-steps`);
	if (!response.ok) throw new Error('Failed to fetch fermentation steps');
	return response.json();
}

export async function updateRecipeFermentationSteps(recipeId: number, steps: FermentationStepInput[]): Promise<FermentationStepResponse[]> {
	const response = await authFetch(`${BASE_URL}/recipes/${recipeId}/fermentation-steps`, {
		method: 'PUT',
		headers: { 'Content-Type': 'application/json' },
		body: JSON.stringify(steps)
	});
	if (!response.ok) throw new Error('Failed to update fermentation steps');
	return response.json();
}

export async function deleteRecipeFermentationSteps(recipeId: number): Promise<void> {
	const response = await authFetch(`${BASE_URL}/recipes/${recipeId}/fermentation-steps`, { method: 'DELETE' });
	if (!response.ok) throw new Error('Failed to delete fermentation steps');
}

// Water Profiles API
export async function fetchRecipeWaterProfiles(recipeId: number): Promise<WaterProfileResponse[]> {
	const response = await authFetch(`${BASE_URL}/recipes/${recipeId}/water-profiles`);
	if (!response.ok) throw new Error('Failed to fetch water profiles');
	return response.json();
}

export async function updateRecipeWaterProfiles(recipeId: number, profiles: WaterProfileInput[]): Promise<WaterProfileResponse[]> {
	const response = await authFetch(`${BASE_URL}/recipes/${recipeId}/water-profiles`, {
		method: 'PUT',
		headers: { 'Content-Type': 'application/json' },
		body: JSON.stringify(profiles)
	});
	if (!response.ok) throw new Error('Failed to update water profiles');
	return response.json();
}

export async function deleteRecipeWaterProfiles(recipeId: number): Promise<void> {
	const response = await authFetch(`${BASE_URL}/recipes/${recipeId}/water-profiles`, { method: 'DELETE' });
	if (!response.ok) throw new Error('Failed to delete water profiles');
}

// Water Adjustments API
export async function fetchRecipeWaterAdjustments(recipeId: number): Promise<WaterAdjustmentResponse[]> {
	const response = await authFetch(`${BASE_URL}/recipes/${recipeId}/water-adjustments`);
	if (!response.ok) throw new Error('Failed to fetch water adjustments');
	return response.json();
}

export async function updateRecipeWaterAdjustments(recipeId: number, adjustments: WaterAdjustmentInput[]): Promise<WaterAdjustmentResponse[]> {
	const response = await authFetch(`${BASE_URL}/recipes/${recipeId}/water-adjustments`, {
		method: 'PUT',
		headers: { 'Content-Type': 'application/json' },
		body: JSON.stringify(adjustments)
	});
	if (!response.ok) throw new Error('Failed to update water adjustments');
	return response.json();
}

export async function deleteRecipeWaterAdjustments(recipeId: number): Promise<void> {
	const response = await authFetch(`${BASE_URL}/recipes/${recipeId}/water-adjustments`, { method: 'DELETE' });
	if (!response.ok) throw new Error('Failed to delete water adjustments');
}

// Miscs API
export async function fetchRecipeMiscs(recipeId: number): Promise<MiscResponse[]> {
	const response = await authFetch(`${BASE_URL}/recipes/${recipeId}/miscs`);
	if (!response.ok) throw new Error('Failed to fetch miscs');
	return response.json();
}

export async function updateRecipeMiscs(recipeId: number, miscs: MiscInput[]): Promise<MiscResponse[]> {
	const response = await authFetch(`${BASE_URL}/recipes/${recipeId}/miscs`, {
		method: 'PUT',
		headers: { 'Content-Type': 'application/json' },
		body: JSON.stringify(miscs)
	});
	if (!response.ok) throw new Error('Failed to update miscs');
	return response.json();
}

export async function deleteRecipeMiscs(recipeId: number): Promise<void> {
	const response = await authFetch(`${BASE_URL}/recipes/${recipeId}/miscs`, { method: 'DELETE' });
	if (!response.ok) throw new Error('Failed to delete miscs');
}

// ---- Web Push (tilt_ui-91a) ----

export async function getVapidPublicKey(): Promise<string> {
	const res = await authFetch(`${BASE_URL}/push/vapid-public-key`);
	if (!res.ok) throw new Error('Could not get the push key');
	return (await res.json()).public_key;
}

export async function pushSubscribe(sub: PushSubscriptionJSON): Promise<void> {
	const res = await authFetch(`${BASE_URL}/push/subscribe`, {
		method: 'POST',
		headers: { 'Content-Type': 'application/json' },
		body: JSON.stringify({
			endpoint: sub.endpoint,
			p256dh: sub.keys?.p256dh,
			auth: sub.keys?.auth
		})
	});
	if (!res.ok) throw new Error('Could not save the subscription');
}

export async function pushUnsubscribe(endpoint: string): Promise<void> {
	await authFetch(`${BASE_URL}/push/unsubscribe`, {
		method: 'POST',
		headers: { 'Content-Type': 'application/json' },
		body: JSON.stringify({ endpoint })
	});
}

export async function pushTest(): Promise<number> {
	const res = await authFetch(`${BASE_URL}/push/test`, { method: 'POST' });
	if (!res.ok) throw new Error('Test failed');
	return (await res.json()).sent;
}
