"""Polymorphic register/stack VM backend for Celestial.

The backend intentionally contains no copy of the original source program. The
compiler has already lowered the source into custom bytecode; this module emits
that bytecode plus a randomized interpreter, encrypted constants, and optional
compression of the bytecode stream.
"""

from __future__ import annotations

import random
from collections import deque
from dataclasses import dataclass

from .bytecode_compiler import BytecodeProgram
from .lexer import scan_tokens

MASK32 = 0xFFFFFFFF


@dataclass(frozen=True, slots=True)
class BytecodeVMArtifact:
    source: str
    key: int
    instruction_count: int
    runtime_layers: int
    decoder_variants: int
    opaque_edges: int
    payload_blocks: int
    micro_ops: int
    control_flow_decoys: int
    dead_code_blocks: int
    anti_tamper_checks: int
    payload_layers: int
    complexity_score: int
    compression_applied: bool
    compression_input_bytes: int
    compressed_payload_bytes: int
    constant_pool_entries: int
    compiled_functions: int
    max_registers: int


def _u32(value: int) -> int:
    return value & MASK32


def _xorshift32(value: int, shifts: tuple[int, int, int]) -> int:
    a, b, c = shifts
    value &= MASK32
    value ^= (value << a) & MASK32
    value ^= value >> b
    value ^= (value << c) & MASK32
    return value & MASK32


def _complexity(program: BytecodeProgram) -> int:
    instructions = sum(len(p.code) for p in program.protos)
    constants = len(program.constants)
    return max(1, min(100, 16 + instructions // 3 + constants // 3 + program.compiled_functions * 5 + program.max_regs * 2))


def _pack_lz(source: bytes) -> bytes:
    """Encode bytes with the C3 LZ format using a bounded rolling index.

    The previous implementation searched the entire 4 KiB history window for
    every source position. This index keeps only positions in that window and
    maps each five-byte prefix to its nearest previous occurrence. Because the
    codec deliberately chooses the nearest match, this preserves its matching
    policy while avoiding a quadratic scan on large VM images.
    """
    header = b"C3" + len(source).to_bytes(4, "little")
    if not source:
        return header

    out = bytearray(header)
    source_length = len(source)
    window = 4096
    latest: dict[int, int] = {}
    recent: deque[tuple[int, int]] = deque()
    indexed_until = 0

    def prefix_key(position: int) -> int:
        # Five bytes fit in a 40-bit integer and avoid allocating byte-slice
        # keys for every indexed position.
        return int.from_bytes(source[position:position + 5], "little")

    def remember_until(end: int) -> None:
        """Index every previously-consumed position up to ``end - 1``."""
        nonlocal indexed_until
        while indexed_until < end:
            position = indexed_until
            if position + 5 <= source_length:
                key = prefix_key(position)
                latest[key] = position
                recent.append((position, key))
            indexed_until += 1

        oldest_valid = end - window
        while recent and recent[0][0] < oldest_valid:
            old_position, old_key = recent.popleft()
            if latest.get(old_key) == old_position:
                del latest[old_key]

    def find_match(position: int, max_length: int) -> tuple[int, int] | None:
        if position + 5 > source_length:
            return None

        previous = latest.get(prefix_key(position))
        if previous is None:
            return None

        distance = position - previous
        if distance < 1 or distance > window:
            return None

        limit = min(max_length, source_length - position)
        length = 5
        while length < limit and source[previous + (length % distance)] == source[position + length]:
            length += 1
        return (length, distance) if length >= 5 else None

    i = 0
    while i < source_length:
        remember_until(i)
        match = find_match(i, 130)
        if match:
            match_length, distance = match
            out.append(0x80 | (match_length - 3))
            out.extend(distance.to_bytes(2, "little"))
            i += match_length
            continue

        literal_start = i
        i += 1
        while i < source_length and i - literal_start < 128:
            remember_until(i)
            # The literal collector only needs to know whether the next
            # token can begin a five-byte back-reference.
            if find_match(i, 5):
                break
            i += 1

        literal = source[literal_start:i]
        out.append(len(literal) - 1)
        out.extend(literal)

    return bytes(out)


def _xor_payload(data: bytes, key: int, shifts: tuple[int, int, int], salt: int) -> list[int]:
    state = _u32(key ^ salt)
    result: list[int] = []
    for index, byte in enumerate(data):
        state = _xorshift32(_u32(state ^ ((index + 1) * 0x45D9)), shifts)
        value = byte ^ (state & 0xFF)
        value = (value + ((index * 13 + salt) & 0xFF)) & 0xFF
        result.append(value)
    return result


def _lua_name(rng: random.Random, used: set[str]) -> str:
    alphabet = "IlOoQqZz"
    while True:
        name = "_" + "".join(rng.choice(alphabet) for _ in range(rng.randint(7, 12)))
        if name not in used:
            used.add(name)
            return name


def _lua_bytes(values: list[int]) -> str:
    return "{" + ",".join(str(v & 0xFF) for v in values) + "}"


def _record_guard(record_xor: int, salt: int, op: int, a: int, b: int) -> int:
    return _u32(record_xor ^ salt ^ op ^ _u32(a * 33) ^ _u32(b * 97))



def _write_u32(out: bytearray, value: int) -> None:
    out.extend(_u32(value).to_bytes(4, "little"))


def _write_bytes(out: bytearray, value: bytes) -> None:
    _write_u32(out, len(value))
    out.extend(value)


def _write_string(out: bytearray, value: str) -> None:
    _write_bytes(out, value.encode("utf-8", "surrogateescape"))


def _record_guard8(record_xor: int, salt: int, op: int, a: int, b: int, c: int, d: int, e: int, nxt: int) -> int:
    return _u32(
        record_xor
        ^ salt
        ^ op
        ^ _u32(a * 33)
        ^ _u32(b * 97)
        ^ _u32(c * 7)
        ^ _u32(d * 11)
        ^ _u32(e * 17)
        ^ _u32(nxt * 193)
    )


def _encode_vm_image(
    program: BytecodeProgram,
    *,
    opcodes: dict[str, int],
    rng: random.Random,
    record_xor: int,
    junk_records: int,
    header_marker: bytes,
    header_order: list[int],
    constant_tags: dict[str, int],
) -> tuple[bytes, int, int, int, int]:
    """Pack constants, prototypes, masks and scrambled records into one image.

    The header marker, header field order, and constant discriminators are
    generated independently for every build. There is deliberately no fixed
    textual VM signature such as ``C4VM`` for offline scanners to key on.
    """
    image = bytearray(header_marker)
    header_values = (len(program.constants), len(program.protos), program.entry_proto)
    for field_index in header_order:
        _write_u32(image, header_values[field_index])

    for value in program.constants:
        if value is None:
            image.append(constant_tags["nil"])
        elif isinstance(value, bool):
            image.append(constant_tags["boolean"])
            image.append(1 if value else 0)
        elif isinstance(value, (int, float)) and not isinstance(value, bool):
            image.append(constant_tags["number"])
            _write_string(image, repr(value))
        elif isinstance(value, str):
            image.append(constant_tags["string"])
            _write_bytes(image, value.encode("utf-8", "surrogateescape"))
        elif isinstance(value, tuple) and all(isinstance(x, str) for x in value):
            image.append(constant_tags["string_tuple"])
            _write_u32(image, len(value))
            for item in value:
                _write_string(image, item)
        else:
            raise ValueError(f"unsupported compiled constant: {type(value).__name__}")

    total_records = 0
    max_registers = program.max_regs
    for proto in program.protos:
        param_count = len(proto.params)
        _write_u32(image, param_count)
        for param in proto.params:
            _write_string(image, param)
        image.append(1 if proto.vararg else 0)
        _write_u32(image, proto.max_regs)
        max_registers = max(max_registers, proto.max_regs)

        real_count = len(proto.code)
        per_proto_decoys = min(64, max(3, junk_records // max(1, len(program.protos))))
        total_count = real_count + per_proto_decoys
        _write_u32(image, total_count)
        _write_u32(image, real_count)

        order = list(range(real_count))
        rng.shuffle(order)
        old_to_new = {old: index + 1 for index, old in enumerate(order)}
        start_pc = old_to_new.get(0, 1)
        _write_u32(image, start_pc)

        op_mask = rng.randrange(1, MASK32)
        arg_mask = rng.randrange(1, MASK32)
        proto_salt = rng.randrange(1, MASK32)
        _write_u32(image, op_mask)
        _write_u32(image, arg_mask)
        _write_u32(image, proto_salt)

        field_order = list(range(8))
        rng.shuffle(field_order)
        image.append(8)
        image.extend(field_order)

        rows: list[tuple[int, int, int, int, int, int, int, int]] = []

        for old_index in order:
            ins = proto.code[old_index]
            a, b, c, d, e = ins.a, ins.b, ins.c, ins.d, ins.e
            if ins.op == "JUMP":
                a = old_to_new.get(a, total_count + 1)
            elif ins.op in {"JUMP_IF_FALSE", "JUMP_IF_TRUE"}:
                b = old_to_new.get(b, total_count + 1)
            elif ins.op == "FOR_CHECK":
                d = old_to_new.get(d, total_count + 1)
            elif ins.op == "ITER_NEXT":
                e = old_to_new.get(e, total_count + 1)
            nxt = old_to_new.get(old_index + 1, total_count + 1)
            op = opcodes[ins.op]
            guard = _record_guard8(record_xor, proto_salt, op, a, b, c, d, e, nxt)
            rows.append((op ^ op_mask, a ^ arg_mask, b ^ arg_mask, c ^ arg_mask, d ^ arg_mask, e ^ arg_mask, nxt ^ arg_mask, guard))

        decoy_start = real_count + 1
        decoy_op = opcodes["DROP"]
        for i in range(per_proto_decoys):
            next_pc = decoy_start + ((i + 1) % per_proto_decoys)
            a = rng.randrange(0, max(1, proto.max_regs + 1))
            b = rng.randrange(0, max(1, proto.max_regs + 1))
            c = rng.randrange(0, max(1, proto.max_regs + 1))
            d = rng.randrange(0, 31)
            e = rng.randrange(0, 31)
            guard = _record_guard8(record_xor, proto_salt, decoy_op, a, b, c, d, e, next_pc)
            rows.append((decoy_op ^ op_mask, a ^ arg_mask, b ^ arg_mask, c ^ arg_mask, d ^ arg_mask, e ^ arg_mask, next_pc ^ arg_mask, guard))

        for record in rows:
            for field_index in field_order:
                _write_u32(image, record[field_index])
        total_records += len(rows)

    trailer = rng.randrange(1, MASK32)
    checksum = 0
    for index, value in enumerate(image):
        checksum = _u32(checksum ^ _u32((value + 1) * (index + 17)))
    _write_u32(image, trailer)
    _write_u32(image, checksum ^ trailer)
    return bytes(image), total_records, max_registers, len(program.protos), len(program.constants)


def _lua_decoder(
    name: str,
    bx: str,
    band: str,
    ls: str,
    rs: str,
    salt: int,
    shifts: tuple[int, int, int],
    local_names: tuple[str, str, str, str, str, str],
) -> str:
    sa, sb, sc = shifts
    data_arg, key_arg, stream_local, output_local, index_local, value_local = local_names
    return (
        f"{name}=function({data_arg},{key_arg})local {stream_local}={bx}({key_arg},{salt});local {output_local}={{}};"
        f"for {index_local}=1,#{data_arg} do {stream_local}={bx}({stream_local},(({index_local}*17881)%4294967296));{stream_local}={bx}({stream_local},{ls}({stream_local},{sa}));"
        f"{stream_local}={bx}({stream_local},{rs}({stream_local},{sb}));{stream_local}={bx}({stream_local},{ls}({stream_local},{sc}));"
        f"local {value_local}=({data_arg}[{index_local}]-(({index_local}-1)*13+{salt}))%256;{output_local}[{index_local}]={bx}({value_local},{band}({stream_local},255)) end;return {output_local} end;"
    )


def build_bytecode_vm(
    program: BytecodeProgram,
    *,
    source: bytes,
    seed: int,
    junk: int,
    control_flow_decoys: int,
    dead_code_blocks: int,
    anti_tamper_checks: int,
    payload_layers: int,
    vm_compression: bool,
) -> BytecodeVMArtifact:
    """Emit the scrambled custom bytecode VM wrapper."""
    rng = random.Random(seed ^ 0xC31B4A29)
    complexity = _complexity(program)

    decoy_count = max(10, int(control_flow_decoys * (0.95 + complexity / 150)) + rng.randrange(1, max(3, junk // 2 + 2)))
    dead_count = max(8, int(dead_code_blocks * (0.95 + complexity / 170)) + rng.randrange(1, 5))
    anti_count = max(3, int(anti_tamper_checks * (0.95 + complexity / 210)) + rng.randrange(0, 4))
    relay_layers = max(3, min(7, payload_layers + 2 + (1 if complexity >= 55 else 0)))
    decoder_variants = max(3, min(5, 3 + (1 if complexity >= 55 else 0)))

    logical_ops = [
        "LOAD_CONST", "LOAD_VAR", "STORE_VAR", "LOAD_GLOBAL", "STORE_GLOBAL",
        "MOVE", "GET_INDEX", "SET_INDEX", "NEW_TABLE", "BIN", "UNARY",
        "PUSH_REG", "CALL", "POP_RESULT", "POP_RESULTS", "DROP_RESULT",
        "LOAD_VARARG", "UNPACK_VARARG", "PUSH_VARARG", "CLOSURE", "ENTER_SCOPE", "LEAVE_SCOPE",
        "MARK_CALL", "EXPAND_RESULT", "CALL_DYNAMIC", "JUMP", "JUMP_IF_FALSE", "JUMP_IF_TRUE",
        "RETURN", "RETURN_CALL", "RETURN_VARARG", "RETURN_STACK", "FOR_CHECK", "ITER_NEXT", "DROP", "HALT",
    ]
    op_values = list(range(1, len(logical_ops) + 1))
    rng.shuffle(op_values)
    opcodes = dict(zip(logical_ops, op_values))
    record_xor = rng.randrange(1, MASK32)

    header_marker = bytes(rng.randrange(0, 256) for _ in range(12))
    header_order = [0, 1, 2]
    rng.shuffle(header_order)
    tag_values = rng.sample(range(17, 250), 5)
    constant_tags = dict(zip(("nil", "boolean", "number", "string", "string_tuple"), tag_values))
    raw_image, total_records, max_registers, compiled_functions, constant_count = _encode_vm_image(
        program,
        opcodes=opcodes,
        rng=rng,
        record_xor=record_xor,
        junk_records=max(junk, dead_count + decoy_count),
        header_marker=header_marker,
        header_order=header_order,
        constant_tags=constant_tags,
    )
    if vm_compression:
        compressed = _pack_lz(raw_image)
        compression_applied = len(compressed) < len(raw_image)
        stored = compressed if compression_applied else raw_image
    else:
        # Compression is opt-in. Do not run the LZ encoder and discard its
        # output when the feature is disabled.
        compression_applied = False
        stored = raw_image

    shifts_pool = [(5, 13, 7), (7, 11, 17), (9, 5, 13), (13, 17, 5), (11, 7, 19)]
    rng.shuffle(shifts_pool)
    layer_count = max(2, min(4, relay_layers - 1, decoder_variants))
    encrypted = stored
    layer_specs: list[tuple[int, int, tuple[int, int, int]]] = []
    payload_key = rng.randrange(1, MASK32)
    for index in range(layer_count):
        layer_key = _u32(payload_key ^ rng.randrange(1, MASK32) ^ (index * 0x9E3779B9))
        salt = rng.randrange(1, 255)
        shifts = shifts_pool[index % len(shifts_pool)]
        encrypted = bytes(_xor_payload(encrypted, layer_key, shifts, salt))
        layer_specs.append((layer_key, salt, shifts))

    used: set[str] = set()
    for token in scan_tokens(source):
        if token.kind == "identifier":
            used.add(token.text.decode("utf-8", "replace"))

    def name() -> str:
        return _lua_name(rng, used)

    bx = name(); band = name(); bor = name(); ls = name(); rs = name()
    char = name(); concat = name(); pack = name(); unpack = name(); typ = name(); nxt = name(); getenv = name()
    payload = name(); decoded = name(); image = name(); cursor = name(); read8 = name(); read32 = name(); readbytes = name(); readstr = name()
    const_fn = name(); const_table = name(); const_cache = name(); proto_table = name(); run = name(); make_fn = name(); bin_fn = name(); unary_fn = name()
    regs = name(); stack = name(); sp = name(); mark = name(); args_name = name(); globals_name = name(); env = name(); pc = name(); opv = name()
    a_name = name(); b_name = name(); c_name = name(); d_name = name(); e_name = name(); nextpc = name(); jumped = name(); row = name(); p_name = name()
    parser_tmp = name(); outer_env = name(); global_fallback = name(); diag = name(); diag_data = name(); diag_buf = name(); diag_state = name()
    marker_table = name(); marker_index = name(); header_values = name(); header_index = name(); header_slot = name(); header_order_local = name()
    const_index = name(); const_kind = name(); const_count_local = name(); proto_count_local = name(); entry_proto_local = name()
    tuple_index = name(); tuple_count = name(); const_bytes_local = name(); const_table_local = name()
    proto_index = name(); proto_local = name(); param_count_local = name(); param_index = name(); params_array_local = name()
    field_count_local = name(); field_index_local = name(); record_field_order = name(); record_index = name(); field_slot = name()
    record_local = name(); field_value_local = name()
    trailer_index = name(); trailer_local = name(); checksum_local = name(); checksum_index = name(); stored_checksum_local = name()
    build_arg = name(); boot_args = name()
    env_ok_name, env_value_name = name(), name()
    # The runtime aliases must be the closure parameters themselves. Generating a
    # second independent set of names leaves the emitted dispatcher calling
    # undefined globals before the body has initialized anything.
    outer_params = [bx, band, bor, ls, rs, char, concat, pack, unpack, typ, nxt, getenv, name()]
    tonumber = outer_params[12]

    decoder_names = [name() for _ in range(layer_count)]
    decoder_locals = [tuple(name() for _ in range(6)) for _ in range(layer_count)]
    decoder_defs = "".join(
        _lua_decoder(fn, bx, band, ls, rs, salt, shifts, locals_)
        for fn, (_, salt, shifts), locals_ in zip(decoder_names, layer_specs, decoder_locals)
    )
    inverse_by_layer = list(decoder_names)

    decompress = name()
    dec_z, dec_n, dec_o, dec_oi, dec_i, dec_h, dec_len, dec_j, dec_dist = [name() for _ in range(9)]
    decompress_def = (
        f"{decompress}=function({dec_z})local {dec_n}={dec_z}[3]+{ls}({dec_z}[4],8)+{ls}({dec_z}[5],16)+{ls}({dec_z}[6],24);local {dec_o}={{}};local {dec_oi}=0;local {dec_i}=7;"
        f"while {dec_i}<=#{dec_z} do local {dec_h}={dec_z}[{dec_i}];{dec_i}={dec_i}+1;if {dec_h}<128 then local {dec_len}={dec_h}+1;for {dec_j}=1,{dec_len} do {dec_oi}={dec_oi}+1;{dec_o}[{dec_oi}]={dec_z}[{dec_i}];{dec_i}={dec_i}+1 end;"
        f"else local {dec_len}=({dec_h}%128)+3;local {dec_dist}={dec_z}[{dec_i}]+{ls}({dec_z}[{dec_i}+1],8);{dec_i}={dec_i}+2;if {dec_dist}<1 or {dec_dist}>{dec_oi} then return nil end;"
        f"for {dec_j}=1,{dec_len} do {dec_oi}={dec_oi}+1;{dec_o}[{dec_oi}]={dec_o}[{dec_oi}-{dec_dist}] end end end;if {dec_oi}~={dec_n} then return nil end;return {dec_o} end;"
    )

    rd8_value, rd32_a, rd32_b, rd32_c, rd32_d = [name() for _ in range(5)]
    rdbytes_count, rdbytes_table, rdbytes_index = [name() for _ in range(3)]
    rdstr_bytes, rdstr_table, rdstr_index = [name() for _ in range(3)]
    reader_defs = (
        f"local {cursor}=1;{read8}=function()local {rd8_value}={image}[{cursor}] or 0;{cursor}={cursor}+1;return {rd8_value} end;"
        f"{read32}=function()local {rd32_a}={read8}();local {rd32_b}={read8}();local {rd32_c}={read8}();local {rd32_d}={read8}();return {rd32_a}+{ls}({rd32_b},8)+{ls}({rd32_c},16)+{ls}({rd32_d},24) end;"
        f"{readbytes}=function()local {rdbytes_count}={read32}();local {rdbytes_table}={{}};for {rdbytes_index}=1,{rdbytes_count} do {rdbytes_table}[{rdbytes_index}]={read8}() end;return {rdbytes_table} end;"
        f"{readstr}=function()local {rdstr_bytes}={readbytes}();local {rdstr_table}={{}};for {rdstr_index}=1,#{rdstr_bytes} do {rdstr_table}[{rdstr_index}]={char}({rdstr_bytes}[{rdstr_index}]) end;return {concat}({rdstr_table}) end;"
    )

    # Keep runtime diagnostics useful without embedding their plaintext in the emitted VM.
    # Each build gets a fresh key and per-message encoded byte arrays.
    diagnostic_messages = {
        1: "Celestial VM: invalid payload magic",
        2: "Celestial VM: payload decoding failed",
        3: "Celestial VM: attempt to call non-function at pc ",
        4: "Celestial VM: CALL_DYNAMIC marker missing",
        5: "Celestial VM: unknown opcode",
        6: "Celestial VM: missing prototype ",
        7: "Celestial VM: missing instruction at pc ",
        8: "Celestial VM: bytecode guard failed at pc ",
        9: "Celestial VM: payload integrity check failed",
        10: "Celestial VM: invalid build argument",
    }
    diagnostic_key = rng.randrange(1, 256)
    encoded_diagnostics: list[list[int]] = []
    for index in range(1, max(diagnostic_messages) + 1):
        message = diagnostic_messages[index].encode("utf-8")
        encoded_diagnostics.append([
            (byte ^ ((diagnostic_key + (pos * 131) + index * 173) & 0xFF)) & 0xFF
            for pos, byte in enumerate(message, 1)
        ])
    diagnostic_table = "{" + ",".join(_lua_bytes(values) for values in encoded_diagnostics) + "}"
    diag_id, diag_tail, diag_index, diag_message = [name() for _ in range(4)]
    diagnostic_def = (
        f"local {diag_data}={diagnostic_table};"
        f"local {diag}=function({diag_id},{diag_tail})local {diag_state}={diag_data}[{diag_id}];local {diag_buf}={{}};"
        f"for {diag_index}=1,#{diag_state} do {diag_buf}[{diag_index}]={char}({bx}({diag_state}[{diag_index}],{band}(({diagnostic_key}+{diag_index}*131+{diag_id}*173)%256))) end;"
        f"local {diag_message}={concat}({diag_buf});if {diag_tail}~=nil then {diag_message}={diag_message}..{diag_tail} end;error({diag_message},0) end;"
    )

    marker_literal = _lua_bytes(list(header_marker))
    header_order_literal = _lua_bytes([value + 1 for value in header_order])
    tag_names = {key: str(value) for key, value in constant_tags.items()}
    proto_slot_order = list(range(1, 9))
    rng.shuffle(proto_slot_order)
    proto_slots = dict(zip(("params", "vararg", "count", "start", "opmask", "argmask", "salt", "code"), proto_slot_order))
    scope_slot_order = list(range(1, 4))
    rng.shuffle(scope_slot_order)
    scope_slots = dict(zip(("parent", "values", "varargs"), scope_slot_order))
    parser = (
        f"local {const_table}={{}};local {proto_table}={{}};local {marker_table}={marker_literal};"
        f"for {marker_index}=1,#{marker_table} do if {read8}()~={marker_table}[{marker_index}] then {diag}(1) end end;"
        f"local {header_values}={{}};local {header_order_local}={header_order_literal};"
        f"for {header_index}=1,3 do {header_slot}={header_order_local}[{header_index}];{header_values}[{header_slot}]={read32}() end;"
        f"local {const_count_local}={header_values}[1];local {proto_count_local}={header_values}[2];local {entry_proto_local}={header_values}[3]+1;"
        f"for {const_index}=1,{const_count_local} do local {const_kind}={read8}();"
        f"if {const_kind}=={tag_names['nil']} then {const_table}[{const_index}]=nil "
        f"elseif {const_kind}=={tag_names['boolean']} then {const_table}[{const_index}]={read8}()~=0 "
        f"elseif {const_kind}=={tag_names['number']} then {const_table}[{const_index}]={tonumber}({readstr}()) "
        f"elseif {const_kind}=={tag_names['string']} then local {const_bytes_local}={readbytes}();local {const_table_local}={{}};for {tuple_index}=1,#{const_bytes_local} do {const_table_local}[{tuple_index}]={char}({const_bytes_local}[{tuple_index}]) end;{const_table}[{const_index}]={concat}({const_table_local}) "
        f"elseif {const_kind}=={tag_names['string_tuple']} then local {tuple_count}={read32}();local {const_table_local}={{}};for {tuple_index}=1,{tuple_count} do {const_table_local}[{tuple_index}]={readstr}() end;{const_table}[{const_index}]={const_table_local} "
        f"else {diag}(2) end end;"
        f"for {proto_index}=1,{proto_count_local} do local {proto_local}={{}};local {params_array_local}={{}};local {param_count_local}={read32}();"
        f"for {param_index}=1,{param_count_local} do {params_array_local}[{param_index}]={readstr}() end;"
        f"{proto_local}[{proto_slots['params']}]={params_array_local};{proto_local}[{proto_slots['vararg']}]={read8}()~=0;{read32}();"
        f"{proto_local}[{proto_slots['count']}]={read32}();{read32}();{proto_local}[{proto_slots['start']}]={read32}();"
        f"{proto_local}[{proto_slots['opmask']}]={read32}();{proto_local}[{proto_slots['argmask']}]={read32}();{proto_local}[{proto_slots['salt']}]={read32}();"
        f"local {record_field_order}={{}};local {field_count_local}={read8}();for {field_index_local}=1,{field_count_local} do {record_field_order}[{field_index_local}]={read8}() end;"
        f"{proto_local}[{proto_slots['code']}]={{}};for {record_index}=1,{proto_local}[{proto_slots['count']}] do local {record_local}={{}};"
        f"for {field_slot}=1,8 do local {field_value_local}={record_field_order}[{field_slot}]+1;{record_local}[{field_value_local}]={read32}() end;"
        f"{proto_local}[{proto_slots['code']}][{record_index}]={record_local} end;{proto_table}[{proto_index}]={proto_local} end;"
        f"local {trailer_index}={cursor};local {trailer_local}={read32}();local {stored_checksum_local}={read32}();local {checksum_local}=0;"
        f"for {checksum_index}=1,{trailer_index}-1 do {checksum_local}={bx}({checksum_local},((({image}[{checksum_index}] or 0)+1)*({checksum_index}+16))%4294967296) end;"
        f"if {stored_checksum_local}~={bx}({checksum_local},{trailer_local}) then {diag}(9) end;"
    )


    const_id_name, const_cached_name, const_value_name = [name() for _ in range(3)]
    bin_op_name, bin_left_name, bin_right_name = [name() for _ in range(3)]
    unary_op_name, unary_value_name = [name() for _ in range(2)]
    const_def = (
        f"local {const_cache}={{}};{const_fn}=function({const_id_name})local {const_cached_name}={const_cache}[{const_id_name}];"
        f"if {const_cached_name}~=nil then return {const_cached_name} end;local {const_value_name}={const_table}[{const_id_name}];"
        f"{const_cache}[{const_id_name}]={const_value_name};return {const_value_name} end;"
    )
    bin_def = (
        f"local {bin_fn}=function({bin_op_name},{bin_left_name},{bin_right_name})"
        f"if {bin_op_name}==2 then return {bin_left_name}=={bin_right_name} elseif {bin_op_name}==3 then return {bin_left_name}~={bin_right_name} "
        f"elseif {bin_op_name}==4 then return {bin_left_name}<{bin_right_name} elseif {bin_op_name}==5 then return {bin_left_name}<={bin_right_name} "
        f"elseif {bin_op_name}==6 then return {bin_left_name}>{bin_right_name} elseif {bin_op_name}==7 then return {bin_left_name}>={bin_right_name} "
        f"elseif {bin_op_name}==8 then return {bin_left_name}+{bin_right_name} elseif {bin_op_name}==9 then return {bin_left_name}-{bin_right_name} "
        f"elseif {bin_op_name}==10 then return {bin_left_name}*{bin_right_name} elseif {bin_op_name}==11 then return {bin_left_name}/{bin_right_name} "
        f"elseif {bin_op_name}==12 then return {bin_left_name}//{bin_right_name} elseif {bin_op_name}==13 then return {bin_left_name}%{bin_right_name} "
        f"elseif {bin_op_name}==14 then return {bin_left_name}^{bin_right_name} elseif {bin_op_name}==15 then return {bin_left_name}..{bin_right_name} "
        f"elseif {bin_op_name}==16 then return {band}({bin_left_name},{bin_right_name}) elseif {bin_op_name}==17 then return {bor}({bin_left_name},{bin_right_name}) "
        f"elseif {bin_op_name}==18 then return {bx}({bin_left_name},{bin_right_name}) elseif {bin_op_name}==19 then return {ls}({bin_left_name},{bin_right_name}) elseif {bin_op_name}==20 then return {rs}({bin_left_name},{bin_right_name}) end end;"
    )
    unary_def = (
        f"local {unary_fn}=function({unary_op_name},{unary_value_name})"
        f"if {unary_op_name}==0 then return -{unary_value_name} elseif {unary_op_name}==1 then return not {unary_value_name} "
        f"elseif {unary_op_name}==2 then return #{unary_value_name} elseif {unary_op_name}==3 then return {bx}({unary_value_name},4294967295) end end;"
    )

    # Every interpreter temporary and nested local gets a build-specific name.
    # These are deliberately generated after scanning the protected source so
    # they cannot collide with source identifiers or one another.
    scope_cursor, scope_index = name(), name()
    global_key, global_value = name(), name()
    vararg_index = name()
    call_argc, call_fp, call_fn, call_args, call_index = [name() for _ in range(5)]
    dyn_marker, dyn_fp, dyn_fn, dyn_argc, dyn_args, dyn_index = [name() for _ in range(6)]
    pop_value, pop_index = name(), name()
    loop_current, loop_limit, loop_step = [name() for _ in range(3)]
    iter_fn, iter_state, iter_control, iter_names, iter_values = [name() for _ in range(5)]
    iter_key, iter_value, iter_index = [name() for _ in range(3)]

    # Build dispatch clauses in a different order every build. The opcode values
    # themselves and all clause-local identifiers are independently randomized.
    clauses = [
        ("LOAD_CONST", f"{regs}[{a_name}]={const_fn}({b_name}+1)"),
        ("LOAD_VAR", f"local {scope_cursor}={env};for {scope_index}=1,{b_name} do {scope_cursor}={scope_cursor}[{scope_slots['parent']}] end;{regs}[{a_name}]={scope_cursor}[{scope_slots['values']}][{const_fn}({c_name}+1)]"),
        ("STORE_VAR", f"local {scope_cursor}={env};for {scope_index}=1,{b_name} do {scope_cursor}={scope_cursor}[{scope_slots['parent']}] end;{scope_cursor}[{scope_slots['values']}][{const_fn}({c_name}+1)]={regs}[{a_name}]"),
        ("LOAD_GLOBAL", f"local {global_key}={const_fn}({b_name}+1);local {global_value}=nil;if {global_fallback} and {global_fallback}~={globals_name} then {global_value}={global_fallback}[{global_key}] end;if {global_value}==nil then {global_value}={globals_name}[{global_key}] end;{regs}[{a_name}]={global_value}"),
        ("STORE_GLOBAL", f"local {global_key}={const_fn}({b_name}+1);if {global_fallback} and {global_fallback}~={globals_name} then {global_fallback}[{global_key}]={regs}[{a_name}] else {globals_name}[{global_key}]={regs}[{a_name}] end"),
        ("MOVE", f"{regs}[{a_name}]={regs}[{b_name}]"),
        ("GET_INDEX", f"{regs}[{a_name}]={regs}[{b_name}][{regs}[{c_name}]]"),
        ("SET_INDEX", f"{regs}[{a_name}][{regs}[{b_name}]]={regs}[{c_name}]"),
        ("NEW_TABLE", f"{regs}[{a_name}]={{}}"),
        ("BIN", f"{regs}[{a_name}]={bin_fn}({d_name},{regs}[{b_name}],{regs}[{c_name}])"),
        ("UNARY", f"{regs}[{a_name}]={unary_fn}({c_name},{regs}[{b_name}])"),
        ("MARK_CALL", f"{sp}={sp}+1;{stack}[{sp}]={mark}"),
        ("PUSH_REG", f"{sp}={sp}+1;{stack}[{sp}]={regs}[{a_name}]"),
        ("PUSH_VARARG", f"for {vararg_index}=1,{args_name}.n do {sp}={sp}+1;{stack}[{sp}]={args_name}[{vararg_index}] end"),
        ("CALL", f'local {call_argc}={a_name};local {call_fp}={sp}-{call_argc};local {call_fn}={stack}[{call_fp}];if {typ}({call_fn})~="function" then {diag}(3,{pc}.." ("..{typ}({call_fn})..")") end;local {call_args}={{}};for {call_index}=1,{call_argc} do {call_args}[{call_index}]={stack}[{call_fp}+{call_index}] end;for {call_index}={call_fp},{sp} do {stack}[{call_index}]=nil end;{sp}={call_fp}-1;{sp}={sp}+1;{stack}[{sp}]={pack}({call_fn}({unpack}({call_args},1,{call_argc})))'),
        ("CALL_DYNAMIC", f'local {dyn_marker}={sp};while {dyn_marker}>=1 and {stack}[{dyn_marker}]~={mark} do {dyn_marker}={dyn_marker}-1 end;if {dyn_marker}<1 then {diag}(4) end;local {dyn_fp}={dyn_marker}+1;local {dyn_fn}={stack}[{dyn_fp}];if {typ}({dyn_fn})~="function" then {diag}(3,{pc}.." ("..{typ}({dyn_fn})..")") end;local {dyn_argc}={sp}-{dyn_fp};local {dyn_args}={{}};for {dyn_index}=1,{dyn_argc} do {dyn_args}[{dyn_index}]={stack}[{dyn_fp}+{dyn_index}] end;for {dyn_index}={dyn_marker},{sp} do {stack}[{dyn_index}]=nil end;{sp}={dyn_marker}-1;{sp}={sp}+1;{stack}[{sp}]={pack}({dyn_fn}({unpack}({dyn_args},1,{dyn_argc})))'),
        ("POP_RESULT", f"local {pop_value}={stack}[{sp}];{stack}[{sp}]=nil;{sp}={sp}-1;{regs}[{a_name}]={pop_value} and {pop_value}[1] or nil"),
        ("POP_RESULTS", f"local {pop_value}={stack}[{sp}];{stack}[{sp}]=nil;{sp}={sp}-1;for {pop_index}=1,{b_name} do {regs}[{a_name}+{pop_index}-1]={pop_value} and {pop_value}[{pop_index}] or nil end"),
        ("EXPAND_RESULT", f"local {pop_value}={stack}[{sp}];{stack}[{sp}]=nil;{sp}={sp}-1;if {pop_value} then for {pop_index}=1,{pop_value}.n do {sp}={sp}+1;{stack}[{sp}]={pop_value}[{pop_index}] end end"),
        ("DROP_RESULT", f"{stack}[{sp}]=nil;{sp}={sp}-1"),
        ("LOAD_VARARG", f"{regs}[{a_name}]={args_name}[1]"),
        ("UNPACK_VARARG", f"for {vararg_index}=1,{b_name} do {regs}[{a_name}+{vararg_index}-1]={args_name}[{vararg_index}] end"),
        ("CLOSURE", f"{regs}[{a_name}]={make_fn}({b_name}+1,{env})"),
        ("ENTER_SCOPE", f"{env}={{[{scope_slots['parent']}]={env},[{scope_slots['values']}]={{}}}}"),
        ("LEAVE_SCOPE", f"{env}={env}[{scope_slots['parent']}]"),
        ("JUMP", f"{pc}={a_name};{jumped}=true"),
        ("JUMP_IF_FALSE", f"if {regs}[{a_name}]==nil or {regs}[{a_name}]==false then {pc}={b_name};{jumped}=true end"),
        ("JUMP_IF_TRUE", f"if {regs}[{a_name}]~=nil and {regs}[{a_name}]~=false then {pc}={b_name};{jumped}=true end"),
        ("FOR_CHECK", f"local {loop_current}={regs}[{a_name}];local {loop_limit}={regs}[{b_name}];local {loop_step}={regs}[{c_name}];if ({loop_step}>=0 and {loop_current}>{loop_limit}) or ({loop_step}<0 and {loop_current}<{loop_limit}) then {pc}={d_name};{jumped}=true end"),
        ("ITER_NEXT", f"local {iter_fn}={regs}[{a_name}];local {iter_state}={regs}[{b_name}];local {iter_control}={regs}[{c_name}];local {iter_names}={const_fn}({d_name}+1);local {iter_values};if {typ}({iter_fn})=='table' then local {iter_key},{iter_value}={nxt}({iter_fn},{iter_control});{iter_values}={{{iter_key},{iter_value}}} else {iter_values}={pack}({iter_fn}({iter_state},{iter_control})) end;if {iter_values}[1]==nil then {pc}={e_name};{jumped}=true else {regs}[{c_name}]={iter_values}[1];for {iter_index}=1,#{iter_names} do {env}[{scope_slots['values']}][{iter_names}[{iter_index}]]={iter_values}[{iter_index}] end end"),
        ("RETURN", f"if {a_name}==0 then return end;return {regs}[{b_name}]"),
        ("RETURN_CALL", f"local {pop_value}={stack}[{sp}];{stack}[{sp}]=nil;{sp}={sp}-1;return {unpack}({pop_value},1,{pop_value}.n)"),
        ("RETURN_VARARG", f"return {unpack}({args_name},1,{args_name}.n)"),
        ("RETURN_STACK", f"return {unpack}({stack},1,{sp})"),
        ("DROP", ""),
        ("HALT", "return"),
    ]
    rng.shuffle(clauses)
    dispatch = "".join(("if" if i == 0 else "elseif") + f" {opv}=={opcodes[k]} then {code} " for i,(k,code) in enumerate(clauses)) + f"else {diag}(5) end"

    run_pid = name()
    run_proto = name()
    run_guard = name()
    run_def = (
        f"{run}=function({run_pid},{env},...)local {regs}={{}};local {stack}={{}};local {sp}=0;local {mark}={{}};local {args_name}={pack}(...);"
        f"local {globals_name}={outer_env};local {run_proto}={proto_table}[{run_pid}];if not {run_proto} then {diag}(6,{run_pid}) end;local {pc}={run_proto}[{proto_slots['start']}] or 1;"
        f"while {pc}<={run_proto}[{proto_slots['count']}] do local {row}={run_proto}[{proto_slots['code']}][{pc}];if not {row} then {diag}(7,{pc}) end;local {opv}={bx}({row}[1],{run_proto}[{proto_slots['opmask']}]);"
        f"local {a_name}={bx}({row}[2],{run_proto}[{proto_slots['argmask']}]);local {b_name}={bx}({row}[3],{run_proto}[{proto_slots['argmask']}]);"
        f"local {c_name}={bx}({row}[4],{run_proto}[{proto_slots['argmask']}]);local {d_name}={bx}({row}[5],{run_proto}[{proto_slots['argmask']}]);"
        f"local {e_name}={bx}({row}[6],{run_proto}[{proto_slots['argmask']}]);local {nextpc}={bx}({row}[7],{run_proto}[{proto_slots['argmask']}]);"
        f"local {run_guard}={bx}({bx}({bx}({record_xor},{run_proto}[{proto_slots['salt']}]),{opv}),{bx}({bx}({bx}({bx}({bx}({bx}({a_name}*33,{b_name}*97),{c_name}*7),{d_name}*11),{e_name}*17),{nextpc}*193)));"
        f'if {row}[8]~={run_guard} then {diag}(8,{pc}) end;local {jumped}=false;{dispatch};if not {jumped} then {pc}={nextpc} end end end;'
    )
    make_pid, make_parent, make_scope, make_args, make_proto, make_index = [name() for _ in range(6)]
    make_def = (
        f"{make_fn}=function({make_pid},{make_parent})return function(...)local {make_scope}={{[{scope_slots['parent']}]={make_parent},[{scope_slots['values']}]={{}}}};local {make_args}={pack}(...);local {make_proto}={proto_table}[{make_pid}];"
        f"for {make_index}=1,#{make_proto}[{proto_slots['params']}] do {make_scope}[{scope_slots['values']}][{make_proto}[{proto_slots['params']}][{make_index}]]={make_args}[{make_index}] end;if {make_proto}[{proto_slots['vararg']}] then {make_scope}[{scope_slots['values']}][{scope_slots['varargs']}]={make_args} end;return {run}({make_pid},{make_scope},{unpack}({make_args},1,{make_args}.n)) end end;"
    )

    # Opaque arithmetic is mixed into the loader and carries no readable diagnostic.
    opaque = []
    for _ in range(anti_count + decoy_count):
        value = rng.randrange(1, MASK32); salt_value = rng.randrange(1, MASK32); shift_value = rng.randrange(1, 24)
        opaque_name = name()
        opaque_xor = value ^ salt_value
        opaque.append(f"do local {opaque_name}={value};{opaque_name}={bx}({opaque_name},{salt_value});{opaque_name}={ls}({opaque_name},{shift_value});{opaque_name}={bx}({opaque_name},{opaque_xor});if {band}({opaque_name},1)==2 then return end end;")

    body = (
        f"return(function({','.join(outer_params)},...)"
        # Prefer the current function environment when the host exposes it, but
        # fall back to Luau's global table.  Some executor/sandbox contexts can
        # omit getfenv even though normal globals such as print remain available.
        f"local {outer_env}=(_G);local {global_fallback}=nil;if {getenv} then local {env_ok_name},{env_value_name}=pcall({getenv},1);if {env_ok_name} and {typ}({env_value_name})=='table' then {global_fallback}={env_value_name} end end;"
        + "".join(opaque)
        + decoder_defs
        + diagnostic_def
        + decompress_def
        + f"local {payload}={_lua_bytes(list(encrypted))};local {decoded}={payload};"
        + "".join(f"{decoded}={inverse_by_layer[index]}({decoded},{layer_specs[index][0]});" for index in reversed(range(layer_count)))
        + (f"{decoded}={decompress}({decoded});" if compression_applied else "")
        + f'if not {decoded} then {diag}(2) end;local {image}={decoded};'
        + reader_defs
        + parser
        + const_def
        + bin_def
        + unary_def
        + run_def
        + make_def
        + f"local {boot_args}={pack}(...);local {build_arg}={boot_args}[1];"
        + f"if {typ}({build_arg})~='string' or #{build_arg}~=32 or {build_arg}:match('^[0-9a-f]+$')==nil then {diag}(10) end;"
        + f"return {run}({entry_proto_local},{{[{scope_slots['parent']}]=nil,[{scope_slots['values']}]={{}}}},{unpack}({boot_args},2,{boot_args}.n));end)"
        + "(" + ",".join([
            "bit32.bxor", "bit32.band", "bit32.bor", "bit32.lshift", "bit32.rshift",
            "string.char", "table.concat", "table.pack", "table.unpack or unpack", "type", "next", "getfenv", "tonumber",
            "...",
        ]) + ");"
    )
    # The outer closure is intentionally invoked with the captured top-level
    # varargs as its final argument expansion. Lua/Luau permits `...` as the
    # final expression of a function-call argument list.
    wrapper = body.replace("\n", "")
    # Each build uses a different compact line layout. Newlines are inserted
    # only after statement delimiters, so they are syntactic whitespace rather
    # than a semantics-changing transform. The seed is build-specific.
    laid_out: list[str] = []
    for segment_index, segment in enumerate(wrapper.split(";")):
        laid_out.append(segment)
        if segment_index < wrapper.count(";") and rng.random() < 0.34:
            laid_out.append(";\n" + " " * rng.randrange(0, 4))
        elif segment_index < wrapper.count(";"):
            laid_out.append(";")
    wrapper = "".join(laid_out)

    return BytecodeVMArtifact(
        source=wrapper,
        key=payload_key,
        instruction_count=total_records,
        runtime_layers=relay_layers + decoder_variants + layer_count + 4,
        decoder_variants=decoder_variants,
        opaque_edges=decoy_count + anti_count,
        payload_blocks=max(1, 1 + dead_count // 2),
        micro_ops=total_records * rng.randint(3, 6) + decoy_count * 3,
        control_flow_decoys=decoy_count,
        dead_code_blocks=dead_count,
        anti_tamper_checks=anti_count,
        payload_layers=layer_count,
        complexity_score=min(100, complexity + 10),
        compression_applied=compression_applied,
        compression_input_bytes=len(raw_image),
        compressed_payload_bytes=len(stored),
        constant_pool_entries=constant_count,
        compiled_functions=compiled_functions,
        max_registers=max_registers,
    )
