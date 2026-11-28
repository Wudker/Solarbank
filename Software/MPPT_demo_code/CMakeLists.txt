cmake_minimum_required(VERSION 3.22)

#
# This file is generated only once,
# and is not re-generated if converter is called multiple times.
#
# User is free to modify the file as much as necessary
#

# Setup compiler settings
set(CMAKE_C_STANDARD 11)
set(CMAKE_C_STANDARD_REQUIRED ON)
set(CMAKE_C_EXTENSIONS ON)


# Define the build type
if(NOT CMAKE_BUILD_TYPE)
    set(CMAKE_BUILD_TYPE "Debug")
endif()

# Set the project name
set(CMAKE_PROJECT_NAME Solar_bank)

# Enable compile command to ease indexing with e.g. clangd
set(CMAKE_EXPORT_COMPILE_COMMANDS TRUE)

# Core project settings
project(${CMAKE_PROJECT_NAME})
message("Build type: " ${CMAKE_BUILD_TYPE})

# Enable CMake support for ASM and C languages
enable_language(C ASM)

# Create an executable object type
add_executable(${CMAKE_PROJECT_NAME})

# Add STM32CubeMX generated sources
add_subdirectory(cmake/stm32cubemx)

# Link directories setup
target_link_directories(${CMAKE_PROJECT_NAME} PRIVATE
    # Add user defined library search paths
)

# Add sources to executable
target_sources(${CMAKE_PROJECT_NAME} PRIVATE
    # Add user sources here
    Core/Src/INA219.c
    Core/Src/mcp401x.c
    Core/Src/mppt_demo.c
)

# Add include paths
target_include_directories(${CMAKE_PROJECT_NAME} PRIVATE
    # Add user defined include paths
)

# Add project symbols (macros)
target_compile_definitions(${CMAKE_PROJECT_NAME} PRIVATE
    # Add user defined symbols
)

# Remove wrong libob.a library dependency when using cpp files
list(REMOVE_ITEM CMAKE_C_IMPLICIT_LINK_LIBRARIES ob)

# Add linked libraries
target_link_libraries(${CMAKE_PROJECT_NAME}
    stm32cubemx

    # Add user defined libraries
)

set(STM32_PROGRAMMER_CLI "" CACHE FILEPATH "Path to STM32CubeProgrammer CLI")
if(NOT STM32_PROGRAMMER_CLI)
    find_program(_STM32_PROGRAMMER_CLI
        NAMES STM32_Programmer_CLI STM32_Programmer_CLI.exe
        HINTS
            "$ENV{STM32CUBE_PROGRAMMER_PATH}"
            "$ENV{STM32CUBE_PROGRAMMER}"
            "$ENV{ProgramFiles}/STMicroelectronics/STM32Cube/STM32CubeProgrammer"
            "C:/Program Files (x86)/STMicroelectronics/STM32Cube/STM32CubeProgrammer"
        PATH_SUFFIXES bin
    )
    if(_STM32_PROGRAMMER_CLI)
        set(STM32_PROGRAMMER_CLI "${_STM32_PROGRAMMER_CLI}" CACHE FILEPATH "Path to STM32CubeProgrammer CLI" FORCE)
    endif()
endif()

if(STM32_PROGRAMMER_CLI)
    add_custom_target(flash
        COMMAND "${STM32_PROGRAMMER_CLI}" -c port=SWD -w "$<TARGET_FILE:${CMAKE_PROJECT_NAME}>" -v -rst
        DEPENDS ${CMAKE_PROJECT_NAME}
        USES_TERMINAL
        VERBATIM
    )
else()
    message(STATUS "STM32CubeProgrammer CLI not found; set STM32_PROGRAMMER_CLI to enable the flash target")
endif()
