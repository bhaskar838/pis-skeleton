# Archive corpus: sources

These RAR and 7z samples come from the libarchive test suite (https://github.com/libarchive/libarchive,
`libarchive/test/`), where they are stored uuencoded. They are used unchanged after decoding, renamed without the
`test_read_format_` prefix:

| File | Contents |
|---|---|
| `rar.rar` | RAR4: two text files, a folder, a symbolic link |
| `rar5_multiple_files_solid.rar` | RAR5 solid archive: four 4 KiB files |
| `rar5_symlink.rar` | RAR5 with symbolic links |
| `rar5_unicode.rar` | RAR5 with non-ASCII names |
| `rar4_encrypted.rar`, `rar5_encrypted.rar` | password-protected file data (RAR5: the second file only) |
| `rar4_encrypted_filenames.rar`, `rar5_encrypted_filenames.rar`, `rar_encryption_header.rar` | encrypted headers |
| `7zip_encryption.7z` | 7z with AES-encrypted data |

Zip, tar and compressed samples are written by the tests themselves; so is a 7z, with `bsdtar`.

## libarchive licence (BSD-2-Clause)

Copyright (c) 2003-2018 Tim Kientzle and the libarchive authors.
All rights reserved.

Redistribution and use in source and binary forms, with or without
modification, are permitted provided that the following conditions
are met:
1. Redistributions of source code must retain the above copyright
   notice, this list of conditions and the following disclaimer
   in this position and unchanged.
2. Redistributions in binary form must reproduce the above copyright
   notice, this list of conditions and the following disclaimer in the
   documentation and/or other materials provided with the distribution.

THIS SOFTWARE IS PROVIDED BY THE AUTHOR(S) ``AS IS'' AND ANY EXPRESS OR
IMPLIED WARRANTIES, INCLUDING, BUT NOT LIMITED TO, THE IMPLIED WARRANTIES
OF MERCHANTABILITY AND FITNESS FOR A PARTICULAR PURPOSE ARE DISCLAIMED.
IN NO EVENT SHALL THE AUTHOR(S) BE LIABLE FOR ANY DIRECT, INDIRECT,
INCIDENTAL, SPECIAL, EXEMPLARY, OR CONSEQUENTIAL DAMAGES (INCLUDING, BUT
NOT LIMITED TO, PROCUREMENT OF SUBSTITUTE GOODS OR SERVICES; LOSS OF USE,
DATA, OR PROFITS; OR BUSINESS INTERRUPTION) HOWEVER CAUSED AND ON ANY
THEORY OF LIABILITY, WHETHER IN CONTRACT, STRICT LIABILITY, OR TORT
(INCLUDING NEGLIGENCE OR OTHERWISE) ARISING IN ANY WAY OUT OF THE USE OF
THIS SOFTWARE, EVEN IF ADVISED OF THE POSSIBILITY OF SUCH DAMAGE.
