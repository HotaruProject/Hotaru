(module
  (memory (export "memory") 1)
  (data (i32.const 0) "per_chat")
  (func (export "schedule") (param i32 i32) (result i64)
    i64.const 8))
