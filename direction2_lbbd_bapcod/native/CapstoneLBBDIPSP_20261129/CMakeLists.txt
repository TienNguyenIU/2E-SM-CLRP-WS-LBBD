cmake_minimum_required (VERSION 3.12)
project(CapstoneLBBDIPSP CXX)
set(CMAKE_CXX_STANDARD 17)
set(CMAKE_CXX_STANDARD_REQUIRED ON)

if(DEFINED ENV{BAPCOD_ROOT} OR DEFINED BAPCOD_ROOT)
    if(DEFINED BAPCOD_ROOT)
        set(BAPCOD_ROOT_PATH ${BAPCOD_ROOT})
    else()
        set(BAPCOD_ROOT_PATH $ENV{BAPCOD_ROOT})
    endif()
    set(CMAKE_MODULE_PATH ${CMAKE_MODULE_PATH}
        ${BAPCOD_ROOT_PATH}/BaPCod/CMake
        ${BAPCOD_ROOT_PATH}/BaPCod/CMake/Packages)
else()
    set(CMAKE_MODULE_PATH ${CMAKE_MODULE_PATH}
        ${CMAKE_CURRENT_SOURCE_DIR}/../../Bapcod/CMake
        ${CMAKE_CURRENT_SOURCE_DIR}/../../Bapcod/CMake/Packages)
endif()

set(CMAKE_MODULE_PATH ${CMAKE_MODULE_PATH}
    ${CMAKE_CURRENT_SOURCE_DIR}/CMake
    ${CMAKE_CURRENT_SOURCE_DIR}/CMake/Packages)

find_package(BcpRcsp)
include(BapcodApplicationProject)
include(Documentation)

if(BcpRcsp_FOUND)
    set(USER_LIBRARIES ${BCP_RCSP_LIBRARY})
    set(USER_INCLUDE_DIR ${BCP_RCSP_INCLUDE_DIR})
    message(STATUS "CapstoneLBBDIPSP: BcpRcsp FOUND — linking ${BCP_RCSP_LIBRARY}")
else()
    message(WARNING "CapstoneLBBDIPSP: BcpRcsp NOT FOUND — the E2 RCSP pricing cannot build.")
endif()

if(DEFINED CAPSTONE_CPLEX_IMPORT_LIB)
    list(APPEND USER_LIBRARIES ${CAPSTONE_CPLEX_IMPORT_LIB})
    message(STATUS "CapstoneLBBDIPSP: linking CPLEX import library ${CAPSTONE_CPLEX_IMPORT_LIB}")
endif()

set_project_version(0 1 0)
try_build_bapcod_application()

target_sources(${PROJECT_NAME} PRIVATE
    ${CMAKE_CURRENT_SOURCE_DIR}/src/E1QuantityColumnOracle.cpp
    ${CMAKE_CURRENT_SOURCE_DIR}/src/E1QuantityModelAdapter.cpp
    ${CMAKE_CURRENT_SOURCE_DIR}/src/E2CumulativeLoadCost.cpp
)
