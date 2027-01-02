cmake_minimum_required(VERSION 3.20)
project(sentinel_vfs_probe C)

set(CMAKE_C_STANDARD 99)
set(CMAKE_C_STANDARD_REQUIRED ON)
set(CMAKE_C_EXTENSIONS OFF)

if(NOT DEFINED SQLITE_INCLUDE_DIR)
    message(FATAL_ERROR "Set SQLITE_INCLUDE_DIR to a directory containing sqlite3ext.h")
endif()

add_library(sentinel_vfs_probe MODULE sentinel_vfs_probe.c)
target_include_directories(sentinel_vfs_probe PRIVATE "${SQLITE_INCLUDE_DIR}")

if(WIN32)
    set_target_properties(sentinel_vfs_probe PROPERTIES PREFIX "" SUFFIX ".dll")
elseif(APPLE)
    set_target_properties(sentinel_vfs_probe PROPERTIES PREFIX "" SUFFIX ".dylib")
else()
    set_target_properties(sentinel_vfs_probe PROPERTIES PREFIX "" SUFFIX ".so")
endif()

if(MSVC)
    target_compile_options(sentinel_vfs_probe PRIVATE /W4 /WX)
else()
    target_compile_options(sentinel_vfs_probe PRIVATE -Wall -Wextra -Werror -fvisibility=hidden)
endif()
