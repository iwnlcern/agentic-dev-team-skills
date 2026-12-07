#!/usr/bin/env python3
"""Emit or check discovery artifacts from the actual frozen implementation graph."""
import argparse
from dataclasses import fields
import hashlib
import json
import re
from re import _parser as regex_parser
from pathlib import Path

from relay_engine import api_definitions, api_platform, api_protocol, api_registry, api_schema, api_wire

TOOLS_DIR = Path(__file__).resolve().parent
GENERATED_PREFIX = 'tools/relay_engine/generated/api/'


def build_registry():
    return api_platform.build_platform().registry


def generate(tools_dir: Path) -> dict[str, bytes]:
    # The root selects destinations only; it never contributes to schema bytes.
    registry = build_registry()
    artifact = api_schema.export_schema(registry, api_definitions.PROTOCOL)
    bindings = {'api_3_0.rs': emit_rust(registry, artifact),
                'api_3_0.ts': emit_typescript(registry, artifact)}
    hashes = {name: hashlib.sha256(body).hexdigest() for name, body in bindings.items()}
    return {GENERATED_PREFIX + name: body for name, body in
            dict(bindings, **{'schema-3.0.json': artifact.canonical_bytes,
                             'manifest.json': build_manifest(artifact, hashes, tuple(registry.operations))}).items()}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument('--write', action='store_true')
    mode.add_argument('--check', action='store_true')
    args = parser.parse_args(argv)
    differing = []
    for name, body in sorted(generate(TOOLS_DIR).items()):
        if not name.startswith(GENERATED_PREFIX) or Path(name).name != name[len(GENERATED_PREFIX):]:
            raise ValueError('invalid_generated_destination')
        path = TOOLS_DIR.parent / name
        if args.write:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(body)
        elif not path.is_file() or path.read_bytes() != body:
            differing.append(name)
    for name in differing:
        print(name)
    return int(bool(differing))



def build_manifest(artifact: api_schema.SchemaArtifact, binding_hashes, operations) -> bytes:
    return api_schema.jcs.jcs_encode({'protocol': artifact.protocol,
        'schema_digest': artifact.digest, 'schema_byte_count': str(artifact.byte_count),
        'bindings': dict(binding_hashes), 'operations': list(operations)})


def _require_supported_rules(artifact):
    d = api_definitions
    classes = (d.Utf8MaxBytes, d.CanonicalUInt64, d.CanonicalBase64,
               d.SortedUnique, d.ProtocolWindowV1, d.SchemaPayloadV1, d.NegotiatedSchemaV1)
    profiles = {cls.kind: {'kind'} | {f.name for f in fields(cls)} for cls in classes}
    rules = json.loads(artifact.canonical_bytes)['x-adt']['rules']
    if not isinstance(rules, list):
        raise ValueError('unsupported_rule_descriptor')
    for rule in rules:
        if (not isinstance(rule, dict) or rule.get('kind') not in profiles
                or set(rule) != profiles[rule['kind']]):
            raise ValueError('unsupported_rule_descriptor')


def _quoted(value):
    return json.dumps(value, ensure_ascii=True)


def _rust_regex(pattern):
    def sequence(tokens):
        pieces = []
        for kind, value in tokens:
            name = str(kind)
            if name == 'LITERAL':
                pieces.append(f'Rx::Class(false, vec![({value}, {value})])')
            elif name == 'NOT_LITERAL':
                pieces.append(f'Rx::Class(true, vec![({value}, {value})])')
            elif name == 'IN':
                negate = bool(value and str(value[0][0]) == 'NEGATE')
                ranges = []
                for tag, item in value[int(negate):]:
                    if str(tag) == 'LITERAL':
                        ranges.append((item, item))
                    elif str(tag) == 'RANGE':
                        ranges.append(item)
                    else:
                        raise ValueError('unsupported_regex_class')
                pieces.append('Rx::Class(' + str(negate).lower() + ', vec![' + ','.join(f'({a},{b})' for a, b in ranges) + '])')
            elif name == 'SUBPATTERN':
                if value[1:3] != (0, 0):
                    raise ValueError('unsupported_regex_flags')
                pieces.append(sequence(value[3]))
            elif name == 'BRANCH':
                pieces.append('Rx::Alt(vec![' + ','.join(sequence(branch) for branch in value[1]) + '])')
            elif name == 'MAX_REPEAT':
                minimum, maximum, child = value
                bound = 'usize::MAX' if str(maximum) == 'MAXREPEAT' else str(maximum)
                pieces.append(f'Rx::Repeat({minimum}, {bound}, Box::new({sequence(child)}))')
            else:
                raise ValueError('unsupported_regex')
        return 'Rx::Seq(vec![' + ','.join(pieces) + '])'
    parsed = regex_parser.parse(pattern, 0)
    if parsed.state.flags & ~re.UNICODE:
        raise ValueError('unsupported_regex_flags')
    return sequence(parsed)


RUST_RUNTIME = r'''
// Generated by tools/generate-api.py. Closed wire values; no external crates.
#![allow(dead_code)]
use std::collections::{BTreeMap, BTreeSet};
#[derive(Clone, Debug, PartialEq)]
pub enum Value { Null, Bool(bool), String(String), Array(Vec<Value>), Object(BTreeMap<String, Value>), Number(u64) }
impl Value {
    pub fn string(&self) -> Result<&str, ()> { if let Self::String(s)=self { Ok(s) } else { Err(()) } }
    pub fn array(&self) -> Result<&[Value], ()> { if let Self::Array(v)=self { Ok(v) } else { Err(()) } }
    pub fn object(&self) -> Result<&BTreeMap<String,Value>, ()> { if let Self::Object(v)=self { Ok(v) } else { Err(()) } }
    pub fn get(&self, k: &str) -> Result<&Value, ()> { self.object()?.get(k).ok_or(()) }
}
pub fn object(items: Vec<(&str, Value)>) -> Value { Value::Object(items.into_iter().map(|(k,v)|(k.to_string(),v)).collect()) }
pub fn text(s: &str) -> Value { Value::String(s.to_string()) }
struct Parser<'a> { bytes: &'a [u8], text: &'a str, at: usize, numbers: bool }
impl Parser<'_> {
    fn ws(&mut self) { while self.at < self.bytes.len() && b" \t\r\n".contains(&self.bytes[self.at]) {self.at+=1;} }
    fn take(&mut self, byte: u8) -> Result<(), ()> { if self.bytes.get(self.at)==Some(&byte) {self.at+=1;Ok(())} else {Err(())} }
    fn hex4(&mut self) -> Result<u32, ()> {let mut n=0; for _ in 0..4 {let b=*self.bytes.get(self.at).ok_or(())?;self.at+=1;n=n*16+char::from(b).to_digit(16).ok_or(())?;}Ok(n)}
    fn string(&mut self) -> Result<String, ()> {
        self.take(b'"')?;let mut out=String::new();
        loop {let b=*self.bytes.get(self.at).ok_or(())?;self.at+=1;
            match b {b'"'=>return Ok(out),0..=31=>return Err(()),b'\\'=>{
                let escaped=*self.bytes.get(self.at).ok_or(())?;self.at+=1;
                match escaped {b'"'=>out.push('"'),b'\\'=>out.push('\\'),b'/'=>out.push('/'),b'b'=>out.push('\u{8}'),b'f'=>out.push('\u{c}'),b'n'=>out.push('\n'),b'r'=>out.push('\r'),b't'=>out.push('\t'),b'u'=>{
                    let mut n=self.hex4()?;if (0xd800..=0xdbff).contains(&n) {self.take(b'\\')?;self.take(b'u')?;let low=self.hex4()?;if !(0xdc00..=0xdfff).contains(&low) {return Err(());}n=0x10000+((n-0xd800)<<10)+(low-0xdc00);}
                    out.push(char::from_u32(n).ok_or(())?);
                },_=>return Err(())}
            },_=>{self.at-=1;let ch=self.text.get(self.at..).ok_or(())?.chars().next().ok_or(())?;self.at+=ch.len_utf8();out.push(ch);}}
        }
    }
    fn value(&mut self, depth: usize) -> Result<Value, ()> {
        if depth>@MAX_JSON_DEPTH@ {return Err(());}self.ws();let b=*self.bytes.get(self.at).ok_or(())?;
        match b {
            b'"'=>Ok(Value::String(self.string()?)),
            b'{' => {self.at+=1;self.ws();let mut map=BTreeMap::new();if self.bytes.get(self.at)==Some(&b'}'){self.at+=1;return Ok(Value::Object(map));}loop{self.ws();let k=self.string()?;self.ws();self.take(b':')?;let v=self.value(depth+1)?;if map.insert(k,v).is_some(){return Err(());}self.ws();if self.bytes.get(self.at)==Some(&b'}'){self.at+=1;break;}self.take(b',')?;}Ok(Value::Object(map))},
            b'[' => {self.at+=1;self.ws();let mut arr=Vec::new();if self.bytes.get(self.at)==Some(&b']'){self.at+=1;return Ok(Value::Array(arr));}loop{arr.push(self.value(depth+1)?);self.ws();if self.bytes.get(self.at)==Some(&b']'){self.at+=1;break;}self.take(b',')?;}Ok(Value::Array(arr))},
            b't'|b'f'|b'n' => {let (word,v)=match b {b't'=>(b"true".as_slice(),Value::Bool(true)),b'f'=>(b"false".as_slice(),Value::Bool(false)),_=>(b"null".as_slice(),Value::Null)};if self.bytes.get(self.at..self.at+word.len())!=Some(word){return Err(());}self.at+=word.len();Ok(v)},
            b'0'..=b'9' if self.numbers => {let start=self.at;while self.bytes.get(self.at).is_some_and(u8::is_ascii_digit){self.at+=1;}let s=std::str::from_utf8(&self.bytes[start..self.at]).map_err(|_|())?;if s.len()>1 && s.starts_with('0'){return Err(());}let n=s.parse().map_err(|_|())?;if n>@MAX_SAFE_JSON_INTEGER@{return Err(());}Ok(Value::Number(n))},
            _=>Err(())
        }
    }
}
fn parse(bytes:&[u8], numbers:bool)->Result<Value,()>{let text=std::str::from_utf8(bytes).map_err(|_|())?;let mut p=Parser{bytes,text,at:0,numbers};let v=p.value(0)?;p.ws();if p.at!=bytes.len(){return Err(());}Ok(v)}
pub fn parse_strict_json(bytes:&[u8])->Result<Value,()>{parse(bytes,false)}
fn quoted(s:&str)->String{let mut out=String::from("\"");for c in s.chars(){match c {'"'=>out.push_str("\\\""),'\\'=>out.push_str("\\\\"),'\u{8}'=>out.push_str("\\b"),'\u{c}'=>out.push_str("\\f"),'\n'=>out.push_str("\\n"),'\r'=>out.push_str("\\r"),'\t'=>out.push_str("\\t"),c if c<' '=>out.push_str(&format!("\\u{:04x}",c as u32)),c=>out.push(c)}}out.push('"');out}
pub fn canonical(v:&Value)->String{match v {Value::Null=>"null".into(),Value::Bool(b)=>b.to_string(),Value::String(s)=>quoted(s),Value::Number(n)=>n.to_string(),Value::Array(a)=>format!("[{}]",a.iter().map(canonical).collect::<Vec<_>>().join(",")),Value::Object(o)=>{let mut keys=o.keys().collect::<Vec<_>>();keys.sort_by_key(|k|k.encode_utf16().collect::<Vec<_>>());format!("{{{}}}",keys.iter().map(|k|format!("{}:{}",quoted(k),canonical(&o[*k]))).collect::<Vec<_>>().join(","))}}}
const B64:&[u8]=b"ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/";
pub fn base64_encode(raw:&[u8])->String{let mut out=String::new();for c in raw.chunks(3){let a=c[0] as usize;let b=*c.get(1).unwrap_or(&0) as usize;let d=*c.get(2).unwrap_or(&0) as usize;out.push(B64[a>>2] as char);out.push(B64[((a&3)<<4)|(b>>4)] as char);out.push(if c.len()>1{B64[((b&15)<<2)|(d>>6)] as char}else{'='});out.push(if c.len()>2{B64[d&63] as char}else{'='});}out}
fn base64_decode(s:&str)->Result<Vec<u8>,()>{if s.len()>@MAX_SCHEMA_BASE64_CHARS@ || s.len()%4!=0{return Err(());}let mut out=Vec::with_capacity(s.len()/4*3);for c in s.as_bytes().chunks(4){let mut n=0u32;for b in c{n=(n<<6)|if *b==b'='{0}else{B64.iter().position(|x|x==b).ok_or(())? as u32};}out.push((n>>16) as u8);if c[2]!=b'='{out.push((n>>8) as u8);}if c[3]!=b'='{out.push(n as u8);}}if out.len()>@MAX_SCHEMA_BYTES@ || base64_encode(&out)!=s{return Err(());}Ok(out)}
fn sha256(raw:&[u8])->String{
 const K:[u32;64]=[0x428a2f98,0x71374491,0xb5c0fbcf,0xe9b5dba5,0x3956c25b,0x59f111f1,0x923f82a4,0xab1c5ed5,0xd807aa98,0x12835b01,0x243185be,0x550c7dc3,0x72be5d74,0x80deb1fe,0x9bdc06a7,0xc19bf174,0xe49b69c1,0xefbe4786,0x0fc19dc6,0x240ca1cc,0x2de92c6f,0x4a7484aa,0x5cb0a9dc,0x76f988da,0x983e5152,0xa831c66d,0xb00327c8,0xbf597fc7,0xc6e00bf3,0xd5a79147,0x06ca6351,0x14292967,0x27b70a85,0x2e1b2138,0x4d2c6dfc,0x53380d13,0x650a7354,0x766a0abb,0x81c2c92e,0x92722c85,0xa2bfe8a1,0xa81a664b,0xc24b8b70,0xc76c51a3,0xd192e819,0xd6990624,0xf40e3585,0x106aa070,0x19a4c116,0x1e376c08,0x2748774c,0x34b0bcb5,0x391c0cb3,0x4ed8aa4a,0x5b9cca4f,0x682e6ff3,0x748f82ee,0x78a5636f,0x84c87814,0x8cc70208,0x90befffa,0xa4506ceb,0xbef9a3f7,0xc67178f2];
 let mut h=[0x6a09e667u32,0xbb67ae85,0x3c6ef372,0xa54ff53a,0x510e527f,0x9b05688c,0x1f83d9ab,0x5be0cd19];let mut data=raw.to_vec();data.push(128);while data.len()%64!=56{data.push(0);}data.extend_from_slice(&((raw.len() as u64)*8).to_be_bytes());
 for chunk in data.chunks(64){let mut w=[0u32;64];for(i,b)in chunk.chunks(4).enumerate(){w[i]=u32::from_be_bytes(b.try_into().unwrap());}for i in 16..64{let a=w[i-15].rotate_right(7)^w[i-15].rotate_right(18)^(w[i-15]>>3);let b=w[i-2].rotate_right(17)^w[i-2].rotate_right(19)^(w[i-2]>>10);w[i]=w[i-16].wrapping_add(a).wrapping_add(w[i-7]).wrapping_add(b);}let(mut a,mut b,mut c,mut d,mut e,mut f,mut g,mut q)=(h[0],h[1],h[2],h[3],h[4],h[5],h[6],h[7]);for i in 0..64{let x=q.wrapping_add(e.rotate_right(6)^e.rotate_right(11)^e.rotate_right(25)).wrapping_add((e&f)^(!e&g)).wrapping_add(K[i]).wrapping_add(w[i]);let y=(a.rotate_right(2)^a.rotate_right(13)^a.rotate_right(22)).wrapping_add((a&b)^(a&c)^(b&c));q=g;g=f;f=e;e=d.wrapping_add(x);d=c;c=b;b=a;a=x.wrapping_add(y);}for(i,x)in[a,b,c,d,e,f,g,q].iter().enumerate(){h[i]=h[i].wrapping_add(*x);}}
 h.iter().map(|x|format!("{x:08x}")).collect()
}
enum Rx{Class(bool,Vec<(u32,u32)>),Seq(Vec<Rx>),Alt(Vec<Rx>),Repeat(usize,usize,Box<Rx>)}
impl Rx{fn positions(&self,s:&[char],at:usize)->BTreeSet<usize>{match self{Self::Class(neg,ranges)=>{if let Some(c)=s.get(at){if ranges.iter().any(|(a,b)|(*a..=*b).contains(&(*c as u32)))!=*neg{return BTreeSet::from([at+1]);}}BTreeSet::new()},Self::Seq(seq)=>{let mut pos=BTreeSet::from([at]);for rx in seq{pos=pos.into_iter().flat_map(|p|rx.positions(s,p)).collect();}pos},Self::Alt(seq)=>seq.iter().flat_map(|rx|rx.positions(s,at)).collect(),Self::Repeat(min,max,rx)=>{let mut result=BTreeSet::new();let mut pos=BTreeSet::from([at]);for n in 0..=(*max).min(s.len()+1){if n>=*min{result.extend(&pos);}let next:BTreeSet<_>=pos.iter().flat_map(|p|rx.positions(s,*p)).collect();if next.is_empty()||next==pos{break;}pos=next;}result}}}}
fn regex_match(rx:Rx,s:&str)->bool{let chars=s.chars().collect::<Vec<_>>();rx.positions(&chars,0).contains(&chars.len())}
fn version(s:&str)->Result<Vec<u16>,()>{s.split('.').map(|x|x.parse().map_err(|_|())).collect()}
fn rule_uint(v:&Value)->bool{v.string().is_ok_and(|s|s.parse::<u64>().is_ok())}
fn rule_utf8(v:&Value,limit:usize)->bool{v.string().is_ok_and(|s|s.len()<=limit)}
fn rule_base64(v:&Value,cache:&mut BTreeMap<String,Vec<u8>>,minimum:usize,maximum:usize)->bool{let Ok(s)=v.string()else{return false;};if !cache.contains_key(s){match base64_decode(s){Ok(raw)=>{cache.insert(s.to_string(),raw);},Err(())=>return false}}cache.get(s).is_some_and(|raw|raw.len()>=minimum&&raw.len()<=maximum)}
fn rule_sorted(v:&Value,key:&str)->bool{let Ok(a)=v.array()else{return false;};a.windows(2).all(|pair|matches!((pair[0].get(key).and_then(Value::string),pair[1].get(key).and_then(Value::string)),(Ok(a),Ok(b)) if a<b))}
fn rule_window(v:&Value,min:&str,max:&str)->bool{let pair=||->Result<bool,()>{let a=version(v.get(min)?.string()?)?;let b=version(v.get(max)?.string()?)?;Ok(a[0]==b[0]&&a<=b)};pair().unwrap_or(false)}
fn rule_payload(v:&Value,cache:&BTreeMap<String,Vec<u8>>,bytes:&str,count:&str,digest:&str)->bool{let check=||->Result<bool,()>{let raw=cache.get(v.get(bytes)?.string()?).ok_or(())?;Ok(raw.len().to_string()==v.get(count)?.string()?&&sha256(raw)==v.get(digest)?.string()?)};check().unwrap_or(false)}
fn record(v:&Value,fields:&[(&str,&str,bool)],depth:usize,cache:&mut BTreeMap<String,Vec<u8>>)->bool{let Ok(o)=v.object()else{return false;};o.keys().all(|k|fields.iter().any(|f|f.0==k))&&fields.iter().all(|(k,t,optional)|match o.get(*k){Some(x)=>valid(t,x,depth+1,cache),None=>*optional})}
pub fn validate_type(name:&str,value:&Value)->bool{valid(name,value,0,&mut BTreeMap::new())}
#[derive(Clone,Debug)]
pub struct ValidatedConnect { protocol: String, digest: String }
pub fn validate_operation_result(operation:&str,value:&Value,context:Option<&ValidatedConnect>)->bool{
 match operation {@RESULT_VALIDATION@ _=>false}
}
pub fn encode_request(operation:&str,id:&str,args:&Value)->Result<Vec<u8>,()>{if !validate_type("RequestId",&text(id)){return Err(());}let name=match operation{@REQUEST_TYPES@ _=>return Err(())};if !validate_type(name,args){return Err(());}let raw=canonical(&object(vec![("request_id",text(id)),("op",text(operation)),("args",args.clone())])).into_bytes();if raw.is_empty()||raw.len()>@MAX_API_FRAME@{return Err(());}let mut out=(raw.len() as u32).to_be_bytes().to_vec();out.extend(raw);Ok(out)}
#[derive(Clone,Debug)]
pub enum DecodedResponse { @RESPONSE_VARIANTS@, Error(ApiError), ConnectionError(ApiError), Unavailable }
pub fn decode_response(frame:&[u8],operation:&str,outstanding:&str,context:Option<&ValidatedConnect>)->DecodedResponse{
 let decode=||->Result<DecodedResponse,()>{if !validate_type("RequestId",&text(outstanding))||frame.len()<5{return Err(());}let n=u32::from_be_bytes(frame[..4].try_into().map_err(|_|())?)as usize;if n==0||n>@MAX_API_FRAME@||frame.len()!=n+4{return Err(());}let value=parse_strict_json(&frame[4..])?;let o=value.object()?;if o.len()!=2{return Err(());}if *value.get("request_id")?==Value::Null{return Ok(DecodedResponse::ConnectionError(ApiError::from_value(value.get("error")?)?));}if value.get("request_id")?.string()?!=outstanding{return Err(());}if let Ok(error)=value.get("error"){return Ok(DecodedResponse::Error(ApiError::from_value(error)?));}let result=value.get("result")?;if !validate_operation_result(operation,result,context){return Err(());}match operation{@RESPONSE_ARMS@_=>Err(())}};
 decode().unwrap_or(DecodedResponse::Unavailable)
}
impl DecodedResponse{pub fn result_value(&self)->Option<Value>{match self{@RESPONSE_VALUES@ _=>None}}}
pub fn supports_schema(schema:&str)->bool{let check=||->Result<bool,()>{let doc=parse(schema.as_bytes(),true)?;let rules=doc.get("x-adt")?.get("rules")?.array()?;let expected=parse(EXPECTED_RULES.as_bytes(),true)?;Ok(rules==expected.array()?)};check().unwrap_or(false)}
pub trait WireType:Sized {fn from_value(v:&Value)->Result<Self,()>;fn to_value(&self)->Value;}
'''

def _runtime_constants(source, replacements=None):
    bounds = {'MAX_API_FRAME': api_wire.MAX_API_FRAME,
              'MAX_SCHEMA_BYTES': api_definitions.MAX_SCHEMA_BYTES,
              'MAX_SCHEMA_BASE64_CHARS': api_definitions.MAX_SCHEMA_BASE64_CHARS,
              'MAX_JSON_DEPTH': api_definitions.MAX_JSON_DEPTH,
              'MAX_SAFE_JSON_INTEGER': api_definitions.MAX_SAFE_JSON_INTEGER,
              'MAX_UINT64': api_definitions.MAX_UINT64}
    values = {name: str(value) for name, value in bounds.items()}
    values.update(replacements or {})
    def substitute(match):
        if match[1] not in values:
            raise ValueError('unknown_template_token')
        return values[match[1]]
    return re.sub(r'@([A-Z0-9_]+)@', substitute, source)


def _identifier(value):
    parts = re.findall(r'[A-Za-z0-9]+', value)
    name = ''.join(part[:1].upper() + part[1:] for part in parts)
    if not name or name[0].isdigit() or name == 'Self':
        name = 'Value' + name
    return name


def _operation_variants(registry):
    variants = {}
    used = {'Error', 'ConnectionError', 'Unavailable'}
    for name in registry.operations:
        variant = {'protocol.connect': 'Connect', 'protocol.schema': 'Schema'}.get(name, _identifier(name))
        if variant in used:
            raise ValueError('binding_name_collision')
        used.add(variant)
        variants[name] = variant
    return variants


def _response_bindings(registry, language):
    variants, arms, values = [], [], []
    for name, variant in _operation_variants(registry).items():
        op = registry.operations[name]
        result_type = op.result_ref.name
        connect = name == 'protocol.connect'
        payload_rule = next((rule for rule in registry.types[result_type].rules
                             if isinstance(rule, api_definitions.SchemaPayloadV1)), None)
        if language == 'rs':
            variants.append(f'{variant}({result_type}' + (',ValidatedConnect' if connect else '') + ')')
            guard = ''
            if payload_rule:
                guard = f'let raw=base64_decode(result.get({_quoted(payload_rule.bytes_field)})?.string()?)?;if !supports_schema(std::str::from_utf8(&raw).map_err(|_|())?){{return Err(());}}'
            context = ',ValidatedConnect{protocol:result.get("protocol")?.string()?.to_string(),digest:result.get("schema_digest")?.string()?.to_string()}' if connect else ''
            arms.append(f'{_quoted(name)}=>{{{guard}Ok(DecodedResponse::{variant}({result_type}::from_value(result)?{context}))}},')
            values.append(f'Self::{variant}(result' + (',_' if connect else '') + ')=>Some(result.to_value()),')
        else:
            kind = {'protocol.connect': 'connect', 'protocol.schema': 'schema'}.get(name, name)
            variants.append('{ kind: ' + _quoted(kind) + '; result: ' + result_type + ('; context: ValidatedConnect' if connect else '') + ' }')
            guard = ''
            if payload_rule:
                guard = f"if (!supportsSchema(decoder.decode(decodeBase64(typed.{payload_rule.bytes_field})))) throw Error('unsupported_schema');"
            context = ', context: connectContext(typed)' if connect else ''
            arms.append(f'if (operation === {_quoted(name)}) {{ const typed = result as {result_type}; {guard}return {{ kind: {_quoted(kind)}, result: typed{context} }}; }}')
    if language == 'rs':
        return ', '.join(variants), ''.join(arms), ''.join(values)
    return ' | '.join(variants), '\n'.join(arms), ''


def _binding_names(registry):
    names = {}
    constants = set(registry.types)
    for name, node in registry.types.items():
        if isinstance(node.shape, api_definitions.LiteralSet):
            values = [_identifier(value) for value in node.shape.values]
            if name + 'Values' in constants:
                raise ValueError('binding_name_collision')
            constants.add(name + 'Values')
        elif isinstance(node.shape, api_definitions.TaggedUnion):
            values = [ref.name.removeprefix('ApiError') if name == 'ApiError' else _identifier(ref.name)
                      for ref in node.shape.arms]
        else:
            continue
        if len(set(values)) != len(values):
            raise ValueError('binding_name_collision')
        names[name] = values
    return names


RUST_KEYWORDS = frozenset('''as break const continue crate else enum extern false fn for if impl
in let loop match mod move mut pub ref return self Self static struct super trait true type
unsafe use where while async await dyn abstract become box do final gen macro override priv
typeof unsized virtual yield try'''.split())


def _rust_field_name(name):
    if name in {'crate', 'self', 'Self', 'super'}:
        raise ValueError('rust_reserved_identifier')
    return f'r#{name}' if name in RUST_KEYWORDS else name


def _rust_types(registry):
    d = api_definitions
    out = []
    names = _binding_names(registry)
    for name, node in registry.types.items():
        shape = node.shape
        if name in RUST_KEYWORDS:
            raise ValueError('rust_reserved_identifier')
        prefix = '#[derive(Clone,Debug,PartialEq)]\n'
        check = f'if !validate_type({_quoted(name)},v) {{return Err(());}}'
        if isinstance(shape, d.Record):
            fields, reads, writes = [], [], []
            for f in shape.fields:
                ident = _rust_field_name(f.name)
                key = _quoted(f.name)
                field_type = f.type_ref.name
                fields.append(f'pub {ident}: ' + (f'Option<{field_type}>' if f.optional else field_type))
                reads.append(f'{ident}: ' + (f'v.object()?.get({key}).map({field_type}::from_value).transpose()?' if f.optional else f'{field_type}::from_value(v.get({key})?)?'))
                writes.append((f'if let Some(value)=&self.{ident}{{o.insert({key}.to_string(),value.to_value());}}' if f.optional else f'o.insert({key}.to_string(),self.{ident}.to_value());'))
            out.append(prefix + f'pub struct {name} {{{",".join(fields)}}}')
            mutable = 'mut ' if writes else ''
            out.append(f'impl WireType for {name}{{fn from_value(v:&Value)->Result<Self,()>{{{check}Ok(Self{{{",".join(reads)}}})}}fn to_value(&self)->Value{{let {mutable}o=BTreeMap::new();{"".join(writes)}Value::Object(o)}}}}')
        elif isinstance(shape, d.LiteralSet):
            out.append(prefix + f'pub enum {name} {{' + ','.join(names[name]) + '}')
            reads = ','.join(f'{_quoted(value)}=>Ok(Self::{variant})' for variant, value in zip(names[name], shape.values))
            writes = ','.join(f'Self::{variant}=>text({_quoted(value)})' for variant, value in zip(names[name], shape.values))
            out.append(f'impl WireType for {name}{{fn from_value(v:&Value)->Result<Self,()>{{match v.string()?{{{reads},_=>Err(())}}}}fn to_value(&self)->Value{{match self{{{writes}}}}}}}')
        elif isinstance(shape, d.String):
            out.append(prefix + f'pub struct {name}(pub String);')
            out.append(f'impl WireType for {name}{{fn from_value(v:&Value)->Result<Self,()>{{{check}Ok(Self(v.string()?.to_string()))}}fn to_value(&self)->Value{{text(&self.0)}}}}')
        elif isinstance(shape, d.Array):
            inner = shape.item.name
            out.append(prefix + f'pub struct {name}(pub Vec<{inner}>);')
            out.append(f'impl WireType for {name}{{fn from_value(v:&Value)->Result<Self,()>{{{check}Ok(Self(v.array()?.iter().map({inner}::from_value).collect::<Result<_,_>>()?))}}fn to_value(&self)->Value{{Value::Array(self.0.iter().map(WireType::to_value).collect())}}}}')
        elif isinstance(shape, d.Nullable):
            inner = shape.inner.name
            out.append(prefix + f'pub struct {name}(pub Option<Box<{inner}>>);')
            out.append(f'impl WireType for {name}{{fn from_value(v:&Value)->Result<Self,()>{{{check}Ok(Self(if *v==Value::Null{{None}}else{{Some(Box::new({inner}::from_value(v)?))}}))}}fn to_value(&self)->Value{{self.0.as_ref().map_or(Value::Null,|v|v.to_value())}}}}')
        elif isinstance(shape, d.TaggedUnion):
            out.append(prefix + f'pub enum {name}{{' + ','.join(f'{variant}({ref.name})' for variant, ref in zip(names[name], shape.arms)) + '}')
            reads = ''.join(f'if let Ok(value)={ref.name}::from_value(v){{return Ok(Self::{variant}(value));}}' for variant, ref in zip(names[name], shape.arms))
            writes = ','.join(f'Self::{variant}(value)=>value.to_value()' for variant in names[name])
            out.append(f'impl WireType for {name}{{fn from_value(v:&Value)->Result<Self,()>{{{check}{reads}Err(())}}fn to_value(&self)->Value{{match self{{{writes}}}}}}}')
        else:
            raise ValueError('unsupported_shape')
    return '\n'.join(out)


def emit_rust(registry, artifact: api_schema.SchemaArtifact) -> bytes:
    _require_supported_rules(artifact)
    d = api_definitions
    branches = []
    for name, node in registry.types.items():
        shape = node.shape
        if isinstance(shape, d.String):
            check = 'v.string().is_ok_and(|s|{let n=s.chars().count(); ' + (f'n>={shape.min_length}' if shape.min_length else 'true')
            if shape.max_length is not None:
                check += f' && n<={shape.max_length}'
            if not any(isinstance(rule, d.CanonicalBase64) for rule in node.rules):
                check += ' && regex_match(' + _rust_regex(shape.pattern) + ',s)'
            check += '})'
        elif isinstance(shape, d.Record):
            fields = ','.join(f'({_quoted(f.name)},{_quoted(f.type_ref.name)},{str(f.optional).lower()})' for f in shape.fields)
            check = f'record(v,&[{fields}],depth,cache)'
        elif isinstance(shape, d.LiteralSet):
            check = 'v.string().is_ok_and(|s|[' + ','.join(_quoted(v) for v in shape.values) + '].contains(&s))'
        elif isinstance(shape, d.Array):
            check = f'v.array().is_ok_and(|a|a.len()<={shape.max_items} && a.iter().all(|x|valid({_quoted(shape.item.name)},x,depth+1,cache)))'
        elif isinstance(shape, d.Nullable):
            check = f'*v==Value::Null || valid({_quoted(shape.inner.name)},v,depth+1,cache)'
        elif isinstance(shape, d.TaggedUnion):
            check = '[' + ','.join(_quoted(ref.name) for ref in shape.arms) + '].iter().filter(|t|valid(t,v,depth+1,cache)).count()==1'
        else:
            raise ValueError('unsupported_shape')
        for rule in node.rules:
            if isinstance(rule, d.Utf8MaxBytes):
                check += f' && rule_utf8(v,{rule.limit})'
            elif isinstance(rule, d.CanonicalUInt64):
                check += ' && rule_uint(v)'
            elif isinstance(rule, d.CanonicalBase64):
                check += f' && rule_base64(v,cache,{1 if name == "DraftBase64" else 0},{rule.max_decoded})'
            elif isinstance(rule, d.SortedUnique):
                check += f' && rule_sorted(v,{_quoted(rule.key)})'
            elif isinstance(rule, d.ProtocolWindowV1):
                check += f' && rule_window(v,{_quoted(rule.min_field)},{_quoted(rule.max_field)})'
            elif isinstance(rule, d.SchemaPayloadV1):
                check += f' && rule_payload(v,cache,{_quoted(rule.bytes_field)},{_quoted(rule.count_field)},{_quoted(rule.digest_field)})'
            else:
                raise ValueError('unsupported_rule')
        branches.append(f'{_quoted(name)}=>{check},')
    validator = 'fn valid(name:&str,v:&Value,depth:usize,cache:&mut BTreeMap<String,Vec<u8>>)->bool{if depth>' + str(d.MAX_JSON_DEPTH) + '{return false;}match name{' + ''.join(branches) + '_=>false}}'
    results = []
    for name, op in registry.operations.items():
        expression = f'validate_type({_quoted(op.result_ref.name)},value)'
        for rule in op.rules:
            if not isinstance(rule, d.NegotiatedSchemaV1):
                raise ValueError('unsupported_rule')
            expression += f' && context.is_some_and(|c|value.get({_quoted(rule.protocol_field)}).and_then(Value::string)==Ok(c.protocol.as_str()) && value.get({_quoted(rule.digest_field)}).and_then(Value::string)==Ok(c.digest.as_str()))'
        results.append(f'{_quoted(name)}=>{expression},')
    variants, arms, values = _response_bindings(registry, 'rs')
    raw = _runtime_constants(RUST_RUNTIME, {
        'RESULT_VALIDATION': ''.join(results),
        'REQUEST_TYPES': ''.join(f'{_quoted(name)}=>{_quoted(op.request_ref.name)},' for name, op in registry.operations.items()),
        'RESPONSE_VARIANTS': variants, 'RESPONSE_ARMS': arms, 'RESPONSE_VALUES': values})
    rules = json.loads(artifact.canonical_bytes)['x-adt']['rules']
    raw += '\nconst EXPECTED_RULES:&str=r###"' + json.dumps(rules, separators=(',', ':')) + '"###;\n'
    return (raw + validator + '\n' + _rust_types(registry) + '\n').encode()

TYPESCRIPT_RUNTIME = r'''
// Generated by tools/generate-api.py. Runtime validation precedes every typed adoption.
export type Json = null | boolean | string | Json[] | { [key: string]: Json };
type Obj = { [key: string]: unknown };
function object(v: unknown): v is Obj { return typeof v === 'object' && v !== null && !Array.isArray(v) && (Object.getPrototypeOf(v) === null || Object.getPrototypeOf(v) === Object.prototype); }
function record(v: unknown): Obj { if (!object(v)) throw Error('protocol_unavailable'); return v; }
function string(v: unknown): string { if (typeof v !== 'string') throw Error('protocol_unavailable'); return v; }
function scalar(s: string): boolean { for (const c of s) { const n = c.codePointAt(0)!; if (n >= 0xd800 && n <= 0xdfff) return false; } return true; }
function parse(text: string, numbers: boolean): unknown {
    let at = 0;
    const ws = (): void => { while (at < text.length && ' \t\r\n'.includes(text[at])) at++; };
    const take = (c: string): void => { if (text[at++] !== c) throw Error('invalid_json'); };
    const quoted = (): string => {
        const start = at; take('"');
        while (at < text.length) { const c = text[at++]; if (c === '"') { const value: unknown = JSON.parse(text.slice(start, at)); const s = string(value); if (!scalar(s)) throw Error('invalid_unicode'); return s; } if (c === '\\') at++; }
        throw Error('invalid_json');
    };
    const value = (depth: number): unknown => {
        if (depth > @MAX_JSON_DEPTH@) throw Error('depth'); ws();
        const c = text[at];
        if (c === '"') return quoted();
        if (c === '{') { at++; ws(); const out: Obj = Object.create(null); if (text[at] === '}') { at++; return out; } while (true) { ws(); const key = quoted(); if (Object.hasOwn(out, key)) throw Error('duplicate_key'); ws(); take(':'); out[key] = value(depth + 1); ws(); if (text[at] === '}') { at++; return out; } take(','); } }
        if (c === '[') { at++; ws(); const out: unknown[] = []; if (text[at] === ']') { at++; return out; } while (true) { out.push(value(depth + 1)); ws(); if (text[at] === ']') { at++; return out; } take(','); } }
        for (const [word, result] of [['true', true], ['false', false], ['null', null]] as const) if (text.startsWith(word, at)) { at += word.length; return result; }
        if (numbers) { const m = /^(?:0|[1-9][0-9]*)/.exec(text.slice(at)); if (m) { at += m[0].length; const n = Number(m[0]); if (!Number.isSafeInteger(n)) throw Error('number'); return n; } }
        throw Error('invalid_json');
    };
    const result = value(0); ws(); if (at !== text.length) throw Error('trailing_data'); return result;
}
function wire(value: unknown, depth = 0): value is Json {
    if (depth > @MAX_JSON_DEPTH@) return false;
    if (value === null || typeof value === 'boolean') return true;
    if (typeof value === 'string') return scalar(value);
    if (Array.isArray(value)) return Object.keys(value).length === value.length && value.every(x => wire(x, depth + 1));
    if (!object(value)) return false;
    return Reflect.ownKeys(value).length === Object.keys(value).length && Object.entries(Object.getOwnPropertyDescriptors(value)).every(([key, desc]) => scalar(key) && 'value' in desc && desc.enumerable && wire(desc.value, depth + 1));
}
export function parseStrictJson(text: string): Json { const v = parse(text, false); if (!wire(v)) throw Error('invalid_json'); return v; }
export function canonical(value: unknown): string {
    if (value === null || typeof value === 'boolean' || typeof value === 'number') return JSON.stringify(value);
    if (typeof value === 'string') { if (!scalar(value)) throw Error('invalid_unicode'); return JSON.stringify(value); }
    if (Array.isArray(value)) return '[' + value.map(canonical).join(',') + ']';
    const o = record(value); return '{' + Object.keys(o).sort().map(k => JSON.stringify(k) + ':' + canonical(o[k])).join(',') + '}';
}
const encoder = new TextEncoder();
const decoder = new TextDecoder('utf-8', { fatal: true, ignoreBOM: true });
const alphabet = 'ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/';
function encodeBase64(raw: Uint8Array): string {
    const parts: string[] = []; for (let i = 0; i < raw.length; i += 3) { const a = raw[i], b = raw[i + 1] ?? 0, c = raw[i + 2] ?? 0; parts.push(alphabet[a >> 2] + alphabet[(a & 3) * 16 + (b >> 4)] + (i + 1 < raw.length ? alphabet[(b & 15) * 4 + (c >> 6)] : '=') + (i + 2 < raw.length ? alphabet[c & 63] : '=')); } return parts.join('');
}
function decodeBase64(s: string): Uint8Array {
    if (s.length > @MAX_SCHEMA_BASE64_CHARS@ || s.length % 4 !== 0) throw Error('base64');
    const out: number[] = []; for (let i = 0; i < s.length; i += 4) { let n = 0; for (let j = 0; j < 4; j++) { const c = s[i + j], digit = c === '=' ? 0 : alphabet.indexOf(c); if (digit < 0) throw Error('base64'); n = (n << 6) | digit; } out.push((n >>> 16) & 255); if (s[i + 2] !== '=') out.push((n >>> 8) & 255); if (s[i + 3] !== '=') out.push(n & 255); }
    const raw = new Uint8Array(out); if (raw.length > @MAX_SCHEMA_BYTES@ || encodeBase64(raw) !== s) throw Error('base64'); return raw;
}
async function digest(raw: Uint8Array): Promise<string> { const input = new Uint8Array(raw); return Array.from(new Uint8Array(await crypto.subtle.digest('SHA-256', input.buffer))).map(x => x.toString(16).padStart(2, '0')).join(''); }
const schema: unknown = @SCHEMA@;
const document = record(schema), definitions = record(document['$defs']);
const metadata = record(document['x-adt']);
const rawRules = metadata['rules'];
if (!Array.isArray(rawRules)) throw Error('unsupported_schema');
const requiredRules: unknown[] = rawRules;
export function supportsSchema(text: string): boolean {
    try { const rules = record(record(parse(text, true))['x-adt'])['rules']; return Array.isArray(rules) && canonical(rules) === canonical(requiredRules); } catch { return false; }
}
async function validate(name: string, value: unknown, cache: Map<string, Uint8Array>, depth: number): Promise<boolean> {
    if (depth > @MAX_JSON_DEPTH@ || !Object.hasOwn(definitions, name)) return false;
    const node = record(definitions[name]);
    const reference = async (ref: unknown, x: unknown): Promise<boolean> => { const text = string(ref); return text.startsWith('#/$defs/') && validate(text.slice(8), x, cache, depth + 1); };
    if (Array.isArray(node['oneOf'])) { let count = 0; for (const branch of node['oneOf']) { const b = record(branch); if (b['type'] === 'null' ? value === null : await reference(b['$ref'], value)) count++; } if (count !== 1) return false; }
    else if (node['type'] === 'string') {
        if (typeof value !== 'string' || !scalar(value)) return false;
        if (Array.isArray(node['enum']) && !node['enum'].includes(value)) return false;
        const count = [...value].length;
        if (typeof node['minLength'] === 'number' && count < node['minLength']) return false;
        if (typeof node['maxLength'] === 'number' && count > node['maxLength']) return false;
        const canonicalBase64 = requiredRules.some(raw => { const rule = record(raw); return rule['kind'] === 'canonical_base64' && rule['type_ref'] === name; });
        if (!canonicalBase64 && typeof node['pattern'] === 'string' && !new RegExp(node['pattern'], 'u').test(value)) return false;
    } else if (node['type'] === 'object') {
        if (!object(value)) return false;
        const properties = record(node['properties']), required = node['required'];
        if (!Array.isArray(required) || Object.keys(value).some(k => !Object.hasOwn(properties, k)) || required.some(k => typeof k !== 'string' || !Object.hasOwn(value, k))) return false;
        for (const [key, item] of Object.entries(value)) if (!await reference(record(properties[key])['$ref'], item)) return false;
    } else if (node['type'] === 'array') {
        if (!Array.isArray(value) || typeof node['maxItems'] !== 'number' || value.length > node['maxItems']) return false;
        for (const item of value) if (!await reference(record(node['items'])['$ref'], item)) return false;
    } else return false;
    for (const raw of requiredRules) {
        const rule = record(raw); if ((rule['type_ref'] ?? rule['array_ref']) !== name) continue;
        const kind = rule['kind'];
        if (kind === 'utf8_max_bytes') { if (encoder.encode(string(value)).length > Number(rule['limit'])) return false; }
        else if (kind === 'canonical_uint64') { if (BigInt(string(value)) > @MAX_UINT64@n) return false; }
        else if (kind === 'canonical_base64') { const s = string(value); if (!cache.has(s)) cache.set(s, decodeBase64(s)); const bytes = cache.get(s); if (!bytes || bytes.length > Number(rule['max_decoded']) || (name === 'DraftBase64' && bytes.length === 0)) return false; }
        else if (kind === 'sorted_unique') { if (!Array.isArray(value)) return false; const names = value.map(x => string(record(x)[string(rule['key'])])); if (names.some((x, i) => i > 0 && names[i - 1] >= x)) return false; }
        else if (kind === 'protocol_window_v1') { const o = record(value), a = string(o[string(rule['min_field'])]).split('.').map(Number), b = string(o[string(rule['max_field'])]).split('.').map(Number); if (a[0] !== b[0] || a[0] > b[0] || (a[0] === b[0] && a[1] > b[1])) return false; }
        else if (kind === 'schema_payload_v1') { const o = record(value), raw = cache.get(string(o[string(rule['bytes_field'])])); if (!raw || String(raw.length) !== o[string(rule['count_field'])] || await digest(raw) !== o[string(rule['digest_field'])]) return false; }
        else return false;
    }
    return true;
}
export async function validateType(name: keyof Types, value: unknown): Promise<boolean> { try { return wire(value) && await validate(name, value, new Map(), 0); } catch { return false; } }
declare const contextBrand: unique symbol;
export type ValidatedConnect = Readonly<{ protocol: string; digest: string; [contextBrand]: true }>;
const contexts = new WeakSet<object>();
function connectContext(result: ConnectResult): ValidatedConnect { const ctx = Object.freeze({ protocol: result.protocol, digest: result.schema_digest }); contexts.add(ctx); return ctx as ValidatedConnect; }
export async function validateOperationResult(operation: string, value: unknown, context?: ValidatedConnect): Promise<boolean> {
    try { const operations = metadata['operations']; if (!Array.isArray(operations)) return false; const op = operations.find(x => record(x)['name'] === operation); if (!op || !wire(value) || !await validate(string(record(op)['result_ref']), value, new Map(), 0)) return false;
        for (const raw of requiredRules) { const rule = record(raw); if (rule['operation'] !== operation) continue; if (rule['kind'] !== 'negotiated_schema_v1' || !context || !contexts.has(context)) return false; const o = record(value); if (o[string(rule['protocol_field'])] !== context.protocol || o[string(rule['digest_field'])] !== context.digest) return false; } return true;
    } catch { return false; }
}
export async function encodeRequest(operation: string, id: string, args: unknown): Promise<Uint8Array> {
    const operations = metadata['operations']; if (!Array.isArray(operations)) throw Error('operation'); const op = operations.find(x => record(x)['name'] === operation);
    if (!op || !await validateType('RequestId', id) || !wire(args) || !await validate(string(record(op)['request_ref']), args, new Map(), 0)) throw Error('invalid_request');
    const raw = encoder.encode(canonical({ request_id: id, op: operation, args })); if (raw.length === 0 || raw.length > @MAX_API_FRAME@) throw Error('frame'); const frame = new Uint8Array(4 + raw.length); new DataView(frame.buffer).setUint32(0, raw.length); frame.set(raw, 4); return frame;
}
export type DecodedResponse = @RESPONSE_VARIANTS@ | { kind: 'error'; error: ApiError } | { kind: 'connection_error'; error: ApiError } | { kind: 'unavailable' };
export async function decodeResponse(frame: Uint8Array, operation: string, outstanding: string, context?: ValidatedConnect): Promise<DecodedResponse> {
    try { if (!await validateType('RequestId', outstanding) || frame.length < 5) throw Error('frame'); const n = new DataView(frame.buffer, frame.byteOffset, frame.byteLength).getUint32(0); if (n === 0 || n > @MAX_API_FRAME@ || frame.length !== n + 4) throw Error('frame'); const value = record(parseStrictJson(decoder.decode(frame.subarray(4)))); if (Object.keys(value).length !== 2) throw Error('correlation');
        if (value['request_id'] === null) { if (!await validateType('ApiError', value['error'])) throw Error('error'); return { kind: 'connection_error', error: value['error'] as ApiError }; }
        if (value['request_id'] !== outstanding) throw Error('correlation');
        if (Object.hasOwn(value, 'error')) { if (!await validateType('ApiError', value['error'])) throw Error('error'); return { kind: 'error', error: value['error'] as ApiError }; }
        const result = value['result']; if (!await validateOperationResult(operation, result, context)) throw Error('result');
        @RESPONSE_ARMS@
        throw Error('operation');
    } catch { return { kind: 'unavailable' }; }
}
'''


def emit_typescript(registry, artifact: api_schema.SchemaArtifact) -> bytes:
    _require_supported_rules(artifact)
    d = api_definitions
    types = []
    names = _binding_names(registry)
    for name, node in registry.types.items():
        shape = node.shape
        if isinstance(shape, d.Record):
            expression = '{' + ';'.join('readonly ' + _quoted(f.name) + ('?' if f.optional else '') + ': ' + f.type_ref.name for f in shape.fields) + '}'
        elif isinstance(shape, d.LiteralSet):
            expression = ' | '.join(_quoted(v) for v in shape.values)
            types.append('export const ' + name + 'Values = {' + ','.join(variant + ': ' + _quoted(value) for variant, value in zip(names[name], shape.values)) + '} as const;')
        elif isinstance(shape, d.String):
            expression = 'string'
        elif isinstance(shape, d.Array):
            expression = 'ReadonlyArray<' + shape.item.name + '>'
        elif isinstance(shape, d.Nullable):
            expression = shape.inner.name + ' | null'
        elif isinstance(shape, d.TaggedUnion):
            expression = ' | '.join(ref.name for ref in shape.arms)
        else:
            raise ValueError('unsupported_shape')
        types.append('export type ' + name + ' = ' + expression + ';')
    types.append('export type Types = {' + ';'.join(_quoted(name) + ': ' + name for name in registry.types) + '};')
    variants, arms, _ = _response_bindings(registry, 'ts')
    body = _runtime_constants(TYPESCRIPT_RUNTIME, {
        'SCHEMA': artifact.canonical_bytes.decode(),
        'RESPONSE_VARIANTS': variants, 'RESPONSE_ARMS': arms})
    return ('\n'.join(types) + '\n' + body.rstrip('\n') + '\n').encode()


if __name__ == '__main__':
    raise SystemExit(main())
