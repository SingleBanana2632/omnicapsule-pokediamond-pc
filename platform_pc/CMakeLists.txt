cmake_minimum_required(VERSION 3.20)

# ---------------------------------------------------------------------------
# Pokemon Diamond / Pearl - native PC port (CMake entry point)
#
#   cmake -S platform_pc -B build-pc -G Ninja \
#         -DCMAKE_C_COMPILER=i686-w64-mingw32-clang   (Windows, llvm-mingw)
#         -DCMAKE_C_FLAGS=-m32 (Linux, with clang and 32-bit libraries)
#   cmake --build build-pc
#
# The port is a 32-bit program: pret/pokediamond is still mostly assembly,
# which tools/pc_port/recomp/dprecomp.py translates to C working on the DS
# data layout (4-byte pointers). The DS ROM is still built by `make` and is
# not touched: PC code lives in platform_pc/ and tools/pc_port/, or under
# #ifdef PLATFORM_PC. See PORTING_ROADMAP.md.
# ---------------------------------------------------------------------------

project(PokeDiamondPC VERSION 0.1.0 LANGUAGES C ASM)

set(CMAKE_C_STANDARD 11)
set(CMAKE_EXPORT_COMPILE_COMMANDS ON)
if(NOT CMAKE_BUILD_TYPE AND NOT CMAKE_CONFIGURATION_TYPES)
    set(CMAKE_BUILD_TYPE RelWithDebInfo CACHE STRING "Build type" FORCE)
endif()
if(NOT CMAKE_SIZEOF_VOID_P EQUAL 4)
    message(FATAL_ERROR "The Diamond/Pearl PC port must be built as a 32-bit program "
                        "(Windows: i686-w64-mingw32-clang; Linux: -m32).")
endif()

get_filename_component(PDP_REPO ${CMAKE_CURRENT_SOURCE_DIR}/.. ABSOLUTE)
set(PDP_GAME_VERSION "DIAMOND" CACHE STRING "DIAMOND or PEARL")
set_property(CACHE PDP_GAME_VERSION PROPERTY STRINGS DIAMOND PEARL)
string(TOLOWER ${PDP_GAME_VERSION} PDP_VERSION_LC)
if(PDP_GAME_VERSION STREQUAL "PEARL")
    set(PDP_EXE pokepearl)
else()
    set(PDP_EXE pokediamond)
endif()

list(APPEND CMAKE_MODULE_PATH ${CMAKE_CURRENT_SOURCE_DIR}/cmake)
include(PdpSDL2)
find_package(OpenGL REQUIRED)
find_package(Python3 COMPONENTS Interpreter REQUIRED)

set(PDP_GEN ${CMAKE_BINARY_DIR}/gen)
set(PDP_RECOMP ${CMAKE_BINARY_DIR}/recomp)
set(PDP_GLUE ${CMAKE_BINARY_DIR}/glue)
set(PDP_TOOLS ${PDP_REPO}/tools/pc_port)

function(pdp_run what)
    execute_process(COMMAND ${ARGN} WORKING_DIRECTORY ${PDP_REPO}
                    RESULT_VARIABLE _r OUTPUT_VARIABLE _o ERROR_VARIABLE _e)
    if(NOT _r EQUAL 0)
        message(FATAL_ERROR "${what} failed:\n${_o}\n${_e}")
    endif()
    string(STRIP "${_o}" _o)
    message(STATUS "${what}: ${_o}")
endfunction()

# --- generated inputs -------------------------------------------------------
pdp_run("NARC indices" ${Python3_EXECUTABLE} ${PDP_TOOLS}/gen_naix.py ${PDP_GEN})
pdp_run("overlay IDs" ${Python3_EXECUTABLE} ${PDP_TOOLS}/gen_overlay_ids.py ${PDP_GEN})
pdp_run("overlay sections" ${Python3_EXECUTABLE} ${PDP_TOOLS}/gen_overlay_sections.py ${PDP_GEN})
pdp_run("message IDs" ${Python3_EXECUTABLE} ${PDP_TOOLS}/gen_msg_headers.py ${PDP_GEN})
file(MAKE_DIRECTORY ${PDP_GEN}/graphics)
pdp_run("graphics" ${Python3_EXECUTABLE} ${PDP_TOOLS}/png2bpp.py
        ${PDP_REPO}/arm9/graphics/unk_020ECAC8.png ${PDP_GEN}/graphics/unk_020ECAC8.4bpp)

# --- C sources --------------------------------------------------------------
file(GLOB PDP_GAME_C ${PDP_REPO}/arm9/src/*.c ${PDP_REPO}/arm9/overlays/*/src/*.c)
file(GLOB _sdk_all ${PDP_REPO}/arm9/lib/NitroSDK/src/*.c)
# Replaced by the PC Nitro layer (platform_pc/nitro) or meaningless on PC.
list(FILTER _sdk_all EXCLUDE REGEX
    ".*/(OS_|FS_|CARD_|CTRDG_|PXI_|SND_|RTC_internal|WM_ks|crt0|MI_dma|MI_memory|MI_swap|MI_uncompress|MI_init|GX_asm|CP_context)[^/]*\\.c$")
# plain C kept from those families: the OS heap, the sound tables
list(APPEND _sdk_all ${PDP_REPO}/arm9/lib/NitroSDK/src/OS_alloc.c ${PDP_REPO}/arm9/lib/NitroSDK/src/SND_util.c)
file(GLOB PDP_NITRO_C ${CMAKE_CURRENT_SOURCE_DIR}/nitro/*.c)
# copies without their `asm` functions nor what the PC layer defines
pdp_run("SDK copies" ${Python3_EXECUTABLE} ${PDP_TOOLS}/strip_funcs.py ${PDP_GEN}/sdk_src
        --defined-in ${PDP_NITRO_C} -- ${_sdk_all})
set(PDP_SDK_C)
foreach(_f ${_sdk_all})
    get_filename_component(_n ${_f} NAME)
    list(APPEND PDP_SDK_C ${PDP_GEN}/sdk_src/${_n})
endforeach()
file(GLOB PDP_LIB_C ${PDP_REPO}/arm9/lib/libnns/src/*.c ${PDP_REPO}/arm9/lib/MSL_C/src/*.c)

# everything compiled with the game's flags, and wrapped by gen_glue.py
set(PDP_WRAPPED_C ${PDP_GAME_C} ${PDP_SDK_C} ${PDP_LIB_C} ${PDP_NITRO_C})

file(GLOB _ovl_inc LIST_DIRECTORIES true ${PDP_REPO}/arm9/overlays/*/include)
set(PDP_GAME_INCLUDES
    ${CMAKE_CURRENT_SOURCE_DIR}/nitro_compat
    ${PDP_GEN}
    ${PDP_REPO}/include
    ${PDP_REPO}/include-mw
    ${PDP_REPO}/arm9/lib/NitroSDK/include
    ${PDP_REPO}/arm9/lib/libnns/include
    ${PDP_REPO}/arm9/lib/NitroSDK/src
    ${_ovl_inc}
    ${PDP_REPO}/files
    ${CMAKE_CURRENT_SOURCE_DIR}
    ${CMAKE_CURRENT_SOURCE_DIR}/nitro)
set(PDP_GAME_DEFINES PLATFORM_PC=1 ${PDP_GAME_VERSION} ENGLISH FS_IMPLEMENT NONMATCHING
    SDK_ARM9 SDK_CODE_ARM SDK_FINALROM PDP_REPO_DIR="${PDP_REPO}")
set(PDP_GAME_OPTIONS
    -include platform_pc_prefix.h
    -fshort-wchar            # wchar_t is 16-bit on the DS
    -malign-double           # host 64-bit types stay 8-aligned (libc, SDL structures)
    -mno-ms-bitfields        # GCC (= ARM/MWCC) structure layout, not Microsoft's:
                             # with u64/s64 aligned to 4 (include/nitro/types.h) the
                             # game's structures have their DS layout (struct Party
                             # 0x590, struct Pokemon 0xEC, save system info...)
    -fsigned-char
    -fms-extensions
    -fno-strict-aliasing
    -fwrapv
    -Wno-error=implicit-function-declaration -Wno-error=int-conversion
    -Wno-error=incompatible-pointer-types -Wno-error=return-type -Wno-error=implicit-int
    -idirafter ${PDP_REPO}/arm9/lib/MSL_C/include   # MSL.h; the host C library comes first
    -w)

# flags as one list (prototype extraction compiles the same way)
set(_flags)
if(CMAKE_C_COMPILER_TARGET)
    list(APPEND _flags "--target=${CMAKE_C_COMPILER_TARGET}")   # clang-NN.exe without a target prefix
endif()
foreach(_i ${PDP_GAME_INCLUDES})
    list(APPEND _flags "-I${_i}")
endforeach()
foreach(_d ${PDP_GAME_DEFINES})
    list(APPEND _flags "-D${_d}")
endforeach()
list(APPEND _flags ${PDP_GAME_OPTIONS})
string(REPLACE ";" "\t" _tflags "${_flags}")
set(_list "")
foreach(_f ${PDP_WRAPPED_C})
    get_filename_component(_d ${_f} DIRECTORY)
    string(APPEND _list "${_f}\t-iquote${_d}\t${_tflags}\n")
endforeach()
file(WRITE ${CMAKE_BINARY_DIR}/wrapped_sources.txt "${_list}")

# --- prototypes, translation, adapters --------------------------------------
pdp_run("prototypes" ${Python3_EXECUTABLE} ${PDP_TOOLS}/recomp/protos.py ${CMAKE_BINARY_DIR}/protos.json
        --cc ${CMAKE_C_COMPILER} --list ${CMAKE_BINARY_DIR}/wrapped_sources.txt)
pdp_run("translation" ${Python3_EXECUTABLE} ${PDP_TOOLS}/recomp/dprecomp.py ${PDP_RECOMP}
        --version ${PDP_VERSION_LC} --cpp ${CMAKE_C_COMPILER} --protos ${CMAKE_BINARY_DIR}/protos.json)
pdp_run("adapters" ${Python3_EXECUTABLE} ${PDP_TOOLS}/recomp/gen_glue.py ${PDP_GLUE}
        --manifest ${PDP_RECOMP}/manifest.json --protos ${CMAKE_BINARY_DIR}/protos.json
        --list ${CMAKE_BINARY_DIR}/wrapped_sources.txt)
file(GLOB_RECURSE _asm_srcs CONFIGURE_DEPENDS ${PDP_REPO}/arm9/asm/*.s ${PDP_REPO}/arm9/overlays/*.s)
set_property(DIRECTORY APPEND PROPERTY CMAKE_CONFIGURE_DEPENDS
    ${PDP_TOOLS}/recomp/dprecomp.py ${PDP_TOOLS}/recomp/gen_glue.py ${PDP_TOOLS}/recomp/protos.py
    ${PDP_TOOLS}/strip_funcs.py ${PDP_TOOLS}/gen_naix.py ${PDP_WRAPPED_C})

file(GLOB PDP_RECOMP_C ${PDP_RECOMP}/rc_*.c)
file(GLOB PDP_RECOMP_S ${PDP_RECOMP}/rcd_*.S)
file(GLOB PDP_GLUE_W ${PDP_GLUE}/w_*.c)

# --- libraries --------------------------------------------------------------
# HAL (host side, no game headers)
add_library(pdp_platform STATIC
    os_pc.c fs_pc.c input_pc.c config_pc.c install_pc.c save_pc.c gfx_pc.c
    png_pc.c audio_pc.c log_pc.c hw_pc.c crash_pc.c cable_pc.c)
target_include_directories(pdp_platform PUBLIC ${CMAKE_CURRENT_SOURCE_DIR})
target_link_libraries(pdp_platform PUBLIC pdp::SDL2 OpenGL::GL)
if(WIN32)
    target_link_libraries(pdp_platform PUBLIC ws2_32)   # cable_pc.c: the launcher's network cable
endif()
target_compile_definitions(pdp_platform PUBLIC PLATFORM_PC=1 PDP_REPO_DIR="${PDP_REPO}" ${PDP_GAME_VERSION})
target_compile_options(pdp_platform PRIVATE -Wall -Wno-unused-parameter)

# translated assembly: plain C on a register file, no game headers
add_library(pdp_recomp STATIC ${PDP_RECOMP_C} ${PDP_RECOMP_S}
    recomp/rt_cpu.c recomp/rt_native.c recomp/rt_symbols.S ${PDP_GEN}/pc_overlay_ids.S)
target_include_directories(pdp_recomp PRIVATE ${CMAKE_CURRENT_SOURCE_DIR}/recomp ${PDP_RECOMP})
target_compile_options(pdp_recomp PRIVATE $<$<COMPILE_LANGUAGE:C>:-O1 -fno-strict-aliasing -fwrapv -w>)
target_compile_options(pdp_recomp PRIVATE $<$<COMPILE_LANGUAGE:ASM>:-Wa,-I${PDP_GEN}>)

# game C + SDK + Nitro layer, through their adapter wrappers
# entries.c registers every translated function with call_addr: nothing
# references it by name, so it must not sit in a static library
add_executable(${PDP_EXE} game_main_pc.c ${PDP_GLUE_W} ${PDP_GLUE}/entries.c
    ${PDP_GEN}/pc_overlay_ids.c ${PDP_GEN}/pc_overlay_sections.c)
target_include_directories(${PDP_EXE} PRIVATE ${PDP_GAME_INCLUDES} ${CMAKE_CURRENT_SOURCE_DIR}/recomp)
target_compile_definitions(${PDP_EXE} PRIVATE ${PDP_GAME_DEFINES})
target_compile_options(${PDP_EXE} PRIVATE ${PDP_GAME_OPTIONS})
target_link_libraries(${PDP_EXE} PRIVATE pdp_recomp pdp_platform)
option(PDP_LINKER_LACKS_DYNAMICBASE "Linker rejects --disable-dynamicbase (Zig): clear the flag after linking" OFF)
if(MINGW OR WIN32)
    target_link_options(${PDP_EXE} PRIVATE -static -Wl,--image-base=0x10000000)
    if(PDP_LINKER_LACKS_DYNAMICBASE)
        add_custom_command(TARGET ${PDP_EXE} POST_BUILD
            COMMAND ${Python3_EXECUTABLE} ${PDP_TOOLS}/clear_dynbase.py $<TARGET_FILE:${PDP_EXE}>)
    else()
        target_link_options(${PDP_EXE} PRIVATE -Wl,--disable-dynamicbase -Wl,--error-limit=0 -Wl,--large-address-aware)
    endif()
else()
    target_link_options(${PDP_EXE} PRIVATE -no-pie -Wl,-Ttext-segment=0x10000000)
endif()
set_target_properties(${PDP_EXE} PROPERTIES RUNTIME_OUTPUT_DIRECTORY ${CMAKE_BINARY_DIR})

# Overlay variables reset on load, main variables on soft reset
# (tools/pc_port/gen_overlay_sections.py): each game source's variables go to
# its module's section. Wrappers are named after their position in the list.
if(WIN32)
    target_compile_definitions(${PDP_EXE} PRIVATE PDP_OVERLAY_RESET=1)
    set(_i 0)
    foreach(_src ${PDP_WRAPPED_C})
        get_filename_component(_name ${_src} NAME)
        string(REGEX REPLACE "[^A-Za-z0-9_]" "_" _name "${_name}")
        string(LENGTH "00${_i}" _l)
        math(EXPR _start "${_l} - 3")
        string(SUBSTRING "00${_i}" ${_start} 3 _num)
        set(_w ${PDP_GLUE}/w_${_num}_${_name}.c)
        if(_src MATCHES "/arm9/overlays/([0-9]+)/src/")
            math(EXPR _ov "${CMAKE_MATCH_1}")
            string(LENGTH "00${_ov}" _l)
            math(EXPR _start "${_l} - 3")
            string(SUBSTRING "00${_ov}" ${_start} 3 _ovn)
            set_source_files_properties(${_w} PROPERTIES COMPILE_OPTIONS
                "-fno-zero-initialized-in-bss;-include;${PDP_GEN}/pc_ovl/ovl_${_ovn}.h")
        elseif(_src MATCHES "/arm9/src/|/sdk_src/|/arm9/lib/")
            set_source_files_properties(${_w} PROPERTIES COMPILE_OPTIONS
                "-fno-zero-initialized-in-bss;-include;${PDP_GEN}/pc_ovl/main.h")
        endif()
        math(EXPR _i "${_i} + 1")
    endforeach()
endif()

# English text layer for a player whose ROM is not English (language = en):
#   cmake --build build-pc --target pdp_lang_en
# reads <build>/<data dir>/fr (the extracted French ROM) and writes the
# repository's English text banks to <build>/<data dir>/en (only when that
# folder does not already hold an English ROM's data).
if(PDP_GAME_VERSION STREQUAL "PEARL")
    set(_pdp_data_dir pc_data_pearl)
else()
    set(_pdp_data_dir pc_data)
endif()
add_custom_target(pdp_lang_en
    COMMAND ${Python3_EXECUTABLE} ${PDP_TOOLS}/build_lang_en.py
            --template ${CMAKE_BINARY_DIR}/${_pdp_data_dir}/fr
            --out ${CMAKE_BINARY_DIR}/${_pdp_data_dir}/en
            --cc ${CMAKE_C_COMPILER} --work ${CMAKE_BINARY_DIR}/lang_en_work
    COMMENT "English text layer -> ${_pdp_data_dir}/en"
    VERBATIM)
