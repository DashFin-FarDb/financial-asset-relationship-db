# ADR 0015: Shared edge types in the GRAC legacy overlay

## Status

Accepted with the implementing change to the GRAC v1 contract.

## Context

GRAC scopes are identified by purpose and predicate, while legacy graph relationships carry an edge type but no predicate identity. The overlay replaces relationships by edge type. When two predicates for one purpose share a type, replacing an existing relationship with only one predicate declared could remove a relationship belonging to the other predicate.

## Decision

Before replacing an existing relationship of a governed edge type, require the candidate revision to declare scopes for every registered predicate with the same purpose and type. Otherwise fail the overlay before publication. Candidate scopes become established only on successful publication. With no existing relationship of that type, the check does not block a partial group. Different purposes are independent.

## Compatibility

The shipped registry has one predicate and is unaffected. Multiple predicates may continue to share an edge type, including on distinct endpoint pairs, when the candidate declares all corresponding scopes. This change adds a fail-closed condition for a previously ambiguous mixed-scope legacy overlay; it does not amend past revisions or results. Predicate provenance and scope retirement are outside this decision.
