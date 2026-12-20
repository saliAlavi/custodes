; The middle block uses an unsupported sort; the other two still load.
(set-info :custodes-function "double")
(declare-const n Int)
(declare-const result Int)
(assert (>= n 0))
(assert (= result (* 2 n)))

(set-info :custodes-function "lookup")
(declare-const table (Array Int Int))
(declare-const result Int)
(assert (= result (select table 0)))

(set-info :custodes-function "negate")
(declare-const flag Bool)
(declare-const result Bool)
(assert (= result (not flag)))
