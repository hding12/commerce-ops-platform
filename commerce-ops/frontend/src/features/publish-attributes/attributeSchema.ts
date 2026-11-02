import { z } from "zod";

const attributeSchema = z.object({
  attribute_id: z.string().min(1),
  name: z.string().optional(),
  required: z.boolean().optional(),
  conditional_required: z.boolean().optional(),
  allow_variations: z.boolean().optional(),
  read_only: z.boolean().optional(),
  value_type: z.string().nullable().optional(),
  hierarchy: z.string().nullable().optional(),
  allow_custom_value: z.boolean().optional(),
  domain: z.array(z.string()).nullable().optional(),
  value_labels: z.array(z.object({ value_id: z.string(), label: z.string() }).passthrough()).nullable().optional(),
  allowed_units: z.array(z.string()).nullable().optional(),
  default_unit: z.string().nullable().optional(),
  value_max_length: z.number().int().positive().nullable().optional(),
}).passthrough();

export const attributeSchemaResponse = z.object({
  data: z.object({
    category_id: z.string().min(1),
    attributes: z.array(attributeSchema),
    retrieved_at: z.string().optional(),
  }).passthrough(),
}).passthrough();

export type ChannelAttribute = z.infer<typeof attributeSchema>;

export function valueLabel(attribute: ChannelAttribute, id: string): string {
  return attribute.value_labels?.find((item) => item.value_id === id)?.label ?? id;
}

export function attributeDisplayName(attribute: ChannelAttribute): string {
  return attribute.name?.trim() || attribute.attribute_id;
}

export function isEditableDimension(attribute: ChannelAttribute, channel: string, publishingModel?: "legacy" | "user_product"): boolean {
  if (attribute.read_only) return false;
  const normalizedChannel = channel.toLowerCase();
  if (normalizedChannel === "paris") return attribute.allow_variations !== false;
  if (["mercado", "mercado_libre", "meli"].includes(normalizedChannel)) {
    if (publishingModel === "user_product") {
      return ["CHILD_PK", "CHILD_DEPENDENT", "ITEM"].includes(attribute.hierarchy ?? "")
        || (!attribute.hierarchy && attribute.allow_variations === true);
    }
    return publishingModel === "legacy" && attribute.allow_variations === true;
  }
  return attribute.allow_variations === true;
}

export function optionValueIsOfficial(attribute: ChannelAttribute, value: string): boolean {
  return !attribute.domain || attribute.domain.includes(value);
}

export function hasUnavailableParisEnumDomain(attribute: ChannelAttribute, channel: string): boolean {
  const finiteParisValue = ["option", "list", "multi_select", "enum"].includes((attribute.value_type ?? "").toLowerCase());
  return channel.toLowerCase() === "paris" && finiteParisValue && !attribute.domain?.length;
}
