import Std
import TransitionLib.Core

set_option warningAsError true

universe u v w

namespace FiniteEnum

variable {σ : Type u} {ε : Type v} {ρ : Type w}

/-- Generic helper: `findSome?` returns `none` iff every element yields `none`. -/
theorem findSome?_eq_none_iff {α : Type u} {β : Type v} (g : α → Option β) :
    ∀ l : List α, l.findSome? g = none ↔ ∀ a ∈ l, g a = none := by
  intro l
  induction l with
  | nil => simp
  | cons x xs ih =>
      cases hg : g x with
      | none => simp [List.findSome?, hg, ih]
      | some _ => simp [List.findSome?, hg]

/-- All pairs from two finite lists. -/
def allPairs (xs : List σ) (ys : List ε) : List (σ × ε) :=
  List.flatMap (fun x => ys.map (fun y => (x, y))) xs

theorem mem_allPairs {s : σ} {e : ε} {states : List σ} {events : List ε} :
    (s, e) ∈ allPairs states events ↔ s ∈ states ∧ e ∈ events := by
  constructor
  · intro h
    simp only [allPairs, List.mem_flatMap, List.mem_map] at h
    rcases h with ⟨x, hx, y, hy, hxy⟩
    injection hxy with hxs hys
    subst x
    subst y
    exact ⟨hx, hy⟩
  · rintro ⟨hs, he⟩
    simp only [allPairs, List.mem_flatMap, List.mem_map]
    exact ⟨s, hs, e, he, rfl⟩

/-- Exhaustive finite counterexample search over `states × events`.
    Returns the first successful outcome violating `bad`. -/
def transitionCounterexample (f : σ → ε → Outcome σ ρ) (states : List σ)
    (events : List ε) (bad : σ → ε → σ → Bool) : Option (σ × ε × σ) :=
  (allPairs states events).findSome? fun (s, e) =>
    match f s e with
    | .ok s' => if bad s e s' then some (s, e, s') else none
    | .err _ => none

/-- Soundness of the enumerator: `none` means `bad` is false on every pair. -/
theorem transitionCounterexample_eq_none_iff (f : σ → ε → Outcome σ ρ)
    (states : List σ) (events : List ε) (bad : σ → ε → σ → Bool) :
    transitionCounterexample f states events bad = none ↔
      ∀ s ∈ states, ∀ e ∈ events, ∀ s', f s e = .ok s' → bad s e s' = false := by
  unfold transitionCounterexample
  rw [findSome?_eq_none_iff]
  constructor
  · intro h s hs e he s' hok
    have hp := h (s, e) (mem_allPairs.mpr ⟨hs, he⟩)
    cases hfe : f s e with
    | err _ => simp [hfe] at hok
    | ok s0 =>
        have heq : s' = s0 := by
          rw [hfe] at hok
          injection hok with hEq
          exact hEq.symm
        subst s'
        cases hbad : bad s e s0 <;> simp [hfe, hbad] at hp ⊢
  · intro h p hp
    rcases p with ⟨s, e⟩
    rcases mem_allPairs.mp hp with ⟨hs, he⟩
    cases hfe : f s e with
    | err _ => simp [hfe]
    | ok s' =>
        have hbf : bad s e s' = false := h s hs e he s' hfe
        simp [hfe, hbf]

/-- Exhaustive finite request-level counterexample search. -/
def requestCounterexample (states : List σ) (events : List ε)
    (bad : σ → ε → Bool) : Option (σ × ε) :=
  (allPairs states events).find? fun (s, e) => bad s e

theorem requestCounterexample_eq_none_iff (states : List σ) (events : List ε)
    (bad : σ → ε → Bool) :
    requestCounterexample states events bad = none ↔
      ∀ s ∈ states, ∀ e ∈ events, bad s e = false := by
  unfold requestCounterexample
  rw [List.find?_eq_none]
  constructor
  · intro h s hs e he
    have hp := h (s, e) (mem_allPairs.mpr ⟨hs, he⟩)
    cases hbad : bad s e <;> simp [hbad] at hp ⊢
  · intro h p hp
    rcases p with ⟨s, e⟩
    rcases mem_allPairs.mp hp with ⟨hs, he⟩
    have hbf := h s hs e he
    cases hbad : bad s e <;> simp [hbad] at hbf ⊢

/-- Finite counterexample search for a relational transition model with an
    explicit finite successor list `succ`. -/
def relCounterexample (states : List σ) (events : List ε)
    (succ : σ → ε → List σ) (bad : σ → ε → σ → Bool) : Option (σ × ε × σ) :=
  (allPairs states events).findSome? fun (s, e) =>
    (succ s e).findSome? fun s' =>
      if bad s e s' then some (s, e, s') else none

theorem relCounterexample_eq_none_iff (states : List σ) (events : List ε)
    (succ : σ → ε → List σ) (bad : σ → ε → σ → Bool) :
    relCounterexample states events succ bad = none ↔
      ∀ s ∈ states, ∀ e ∈ events, ∀ s' ∈ succ s e, bad s e s' = false := by
  unfold relCounterexample
  rw [findSome?_eq_none_iff]
  constructor
  · intro h s hs e he s' hsucc
    have hp := h (s, e) (mem_allPairs.mpr ⟨hs, he⟩)
    rw [findSome?_eq_none_iff] at hp
    have hq := hp s' hsucc
    cases hbad : bad s e s' <;> simp [hbad] at hq ⊢
  · intro h p hp
    rcases p with ⟨s, e⟩
    rcases mem_allPairs.mp hp with ⟨hs, he⟩
    rw [findSome?_eq_none_iff]
    intro s' hsucc
    have hbf : bad s e s' = false := h s hs e he s' hsucc
    cases hbad : bad s e s' <;> simp [hbad] at hbf ⊢

/-- True iff every successful outcome from `states × events` stays in `states`.
    Callers must check this to know their finite domain is exhaustive. -/
def closedUnder [DecidableEq σ] (f : σ → ε → Outcome σ ρ) (states : List σ)
    (events : List ε) : Bool :=
  (allPairs states events).all fun (s, e) =>
    match f s e with
    | .ok s' => decide (s' ∈ states)
    | .err _ => true

/-- Bounded BFS of reachable states; `fuel` limits exploration depth. -/
def reachableUpTo [BEq σ] (f : σ → ε → Outcome σ ρ) (events : List ε)
    (init : σ) : Nat → List σ
  | 0 => [init]
  | n + 1 =>
      let prev := reachableUpTo f events init n
      (prev ++ List.flatMap (fun s =>
        events.filterMap fun e =>
          match f s e with
          | .ok s' => some s'
          | .err _ => none) prev).eraseDups

end FiniteEnum
