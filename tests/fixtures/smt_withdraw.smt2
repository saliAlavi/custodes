; The SPECS.md section 4 `withdraw` contract in Custodes' SMT-LIB2 convention.
(set-logic ALL)
(set-info :custodes-function "withdraw")     ; starts a new function block
(declare-const balance Int)                  ; parameters, in declaration order
(declare-const amount Int)
(declare-const result Int)                   ; the return value
(assert (! (>= balance 0) :named pre_balance_nonneg))
(assert (! (> amount 0) :named pre_amount_pos))
(assert (! (>= result 0) :named post_nonneg))
(assert (! (=> (<= amount balance) (= result (- balance amount))) :named post_debit))
(assert (! (=> (> amount balance) (= result balance)) :named post_refuse))
(set-info :custodes-domain-bounds "balance 0 1000; amount 1 1000")
(check-sat)
(get-model)
