import hashlib
import re

from collections import defaultdict
from typing import Dict, Hashable, Iterable, List, Optional, Set, Tuple


NUM_HASHES = 128
SHINGLE_SIZE = 3
DEFAULT_BANDS = 32

_PRIME = (1 << 61) - 1  # A large prime number for hashing
_TOKEN_RE = re.compile(r"[a-z0-9]+")  # Regular expression to match tokens (alphanumeric characters)

Signature = Tuple[int, ...]  # Type alias for a MinHash signature


def tokenize(text:str) -> List[str]:
    return _TOKEN_RE.findall(str(text).lower())


def word_shingles(text: str, size: int = SHINGLE_SIZE) -> Set[str]:
    if size <= 0:
        raise ValueError("Shingle size must be positive")
    
    tokens = tokenize(text)
    if len(tokens) < size:
        return set()
    
    return {" ".join(tokens[i:i+size]) for i in range(len(tokens) - size + 1)}


def exact_jaccard(left: Set[str], right: Set[str]) -> float:
    if not left and not right:
        return 1.0
    if not left or not right:
        return 0.0
    return len(left & right) / float(len(left | right))


class MinHash:
    def __init__(self, num_hashes: int = NUM_HASHES, seed: int = 580) -> None:
        if num_hashes <= 0:
            raise ValueError("Number of hashes must be positive")
        
        self.num_hashes = num_hashes
        self.seed = seed
        self._coef = tuple(self._make_coef(i) for i in range(num_hashes))
    
    def signature(self, text: str) -> Signature:
        return self.signature_for_shingles(word_shingles(text))
    
    def signature_for_shingles(self, shingles: Iterable[str]) -> Signature:
        minimums = [_PRIME] * self.num_hashes
        found = False
        
        for shingle in shingles:
            found = True
            val = self._stable_hash(shingle)
            
            for i, (coef, offset) in enumerate(self._coef):
                hashed = (coef * val + offset) % _PRIME
                if hashed < minimums[i]:
                    minimums[i] = hashed
        
        if not found:
            return (_PRIME,) * self.num_hashes
        
        return tuple(minimums)
    
    def similarity(self, left: Signature, right: Signature) -> float:
        self._validate_signature(left)
        self._validate_signature(right)
        
        matches = sum(left_val == right_val for left_val, right_val in zip(left, right))
        
        return matches / float(self.num_hashes)
    
    def is_empty(self, signature: Signature) -> bool:
        self._validate_signature(signature)
        return all(val == _PRIME for val in signature)
    
    def _make_coef(self, index: int) -> Tuple[int, int]:
        coef = 1 + self._seeded_value(index, "a") % (_PRIME - 1)
        offset = self._seeded_value(index, "b") % _PRIME
        
        return coef, offset
    
    
    def _seeded_value(self, index: int, label: str) -> int:
        data = f"{self.seed}:{index}:{label}".encode("utf-8")
        digest = hashlib.blake2b(
            data,
            digest_size=8,
            person=b"minhash-seeds"
        ).digest()
        
        return int.from_bytes(digest, byteorder="big")
    
    @staticmethod
    def _stable_hash(shingle: str) -> int:
        digest = hashlib.blake2b(
            shingle.encode("utf-8"),
            digest_size=8,
            person=b"minhash-shingle"
        ).digest()
        
        return int.from_bytes(digest, byteorder="big")
    
    def _validate_signature(self, signature: Signature) -> None:
        if len(signature) != self.num_hashes:
            raise ValueError(f"Signature length {len(signature)} does not match expected {self.num_hashes}")


class LSH:
    def __init__(self, minhash: Optional[MinHash] = None, bands: int = DEFAULT_BANDS) -> None:
        self.minhash = minhash or MinHash()
        
        if bands <= 0:
            raise ValueError("Number of bands must be positive")
        if self.minhash.num_hashes % bands != 0:
            raise ValueError("Number of hashes must be divisible by number of bands")
        
        self.bands = bands
        self.rows_per_band = self.minhash.num_hashes // bands
        self._buckets: Dict[Tuple[int, Tuple[int, ...]], Set[Hashable]] = defaultdict(set)
        self._signatures: Dict[Hashable, Signature] = {}
    
    def add(self, key: Hashable, text: str) -> Signature:
        signature = self.minhash.signature(text)
        self.add_signature(key, signature)
        
        return signature
    
    def add_signature(self, key: Hashable, signature: Signature) -> None:
        self.minhash._validate_signature(signature)
        
        if key in self._signatures:
            self.remove(key)
        
        self._signatures[key] = signature
        
        if self.minhash.is_empty(signature):
            return
        
        for bucket_key in self._bucket_keys(signature):
            self._buckets[bucket_key].add(key)
    
    def query(self, text: str) -> Set[Hashable]:
        return self.query_signature(self.minhash.signature(text))
    
    def query_signature(self, signature: Signature) -> Set[Hashable]:
        self.minhash._validate_signature(signature)
        
        if self.minhash.is_empty(signature):
            return set()
        
        candidates: Set[Hashable] = set()
        for bucket_key in self._bucket_keys(signature):
            candidates.update(self._buckets.get(bucket_key, set()))
        
        return candidates
    
    def search(self, text: str, thresh: float = 0.0) -> List[Tuple[Hashable, float]]:
        if not 0.0 <= thresh <= 1.0:
            raise ValueError("Threshold must be between 0 and 1")
        
        signature = self.minhash.signature(text)
        matches = []
        
        for key in self.query_signature(signature):
            score = self.minhash.similarity(signature, self._signatures[key])
            
            if score >= thresh:
                matches.append((key, score))
            
        return sorted(matches, key=lambda match: (-match[1], repr(match[0])))
    
    def get_signature(self, key: Hashable) -> Signature:
        return self._signatures[key]
    
    def remove(self, key: Hashable) -> None:
        signature = self._signatures.pop(key)
        
        if self.minhash.is_empty(signature):
            return
        
        for bucket_key in self._bucket_keys(signature):
            bucket = self._buckets[bucket_key]
            bucket.discard(key)
            if not bucket:
                del self._buckets[bucket_key]
    
    def __len__(self) -> int:
        return len(self._signatures)
    
    def _bucket_keys(self, signature: Signature) -> Iterable[Tuple[int, Tuple[int, ...]]]:
        for band in range(self.bands):
            s = band * self.rows_per_band
            e = s + self.rows_per_band
            yield band, signature[s:e]